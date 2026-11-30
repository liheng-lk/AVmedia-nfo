from pathlib import Path

import httpx

from avmedia.config import AppConfig, MDCzConfig
from avmedia.database import StateDatabase
from avmedia.integrations.mdcz import MDCzClient
from avmedia.workflow import MetadataWorkflow


def test_mdcz_api_key_path_mapping_and_task_polling(tmp_path):
    media=tmp_path/"avmedia"
    coded=media/"有番号"
    coded.mkdir(parents=True)
    requests=[]
    def handler(request):
        requests.append(request)
        assert request.headers["Authorization"]=="Bearer mdcz-secret"
        if request.method=="GET":
            return httpx.Response(200,json={"tasks":[{"taskId":"job-1","status":"completed"}]})
        assert request.url.path=="/api/automation/scrape/start"
        import json
        assert json.loads(request.content)=={"path":"/mdcz/library/有番号","libraryId":"lib-1"}
        return httpx.Response(202,json={"task":{"id":"job-1"},"duplicate":False})
    cfg=MDCzConfig(enabled=True,base_url="http://mdcz.test",api_key="mdcz-secret",
                   library_id="lib-1",media_root="/mdcz/library")
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        with MDCzClient(cfg,http_client=http) as client:
            assert client.test_connection()["ok"]
            mapped=client.map_path(coded,media)
            assert mapped=="/mdcz/library/有番号"
            result=client.start_scrape(mapped)
            assert result["task"]["id"]=="job-1"
            assert client.wait_for_task("job-1",poll_interval_sec=0)["status"]=="completed"
    assert len(requests)==3


def test_metadata_workflow_dispatches_coded_to_mdcz_uncoded_to_ffmpeg(tmp_path,monkeypatch):
    import avmedia.workflow as workflow
    root=tmp_path/"media"
    coded=root/"有番号"/"SSIS-123"
    uncoded=root/"无番号"/"旅行记录"
    coded.mkdir(parents=True)
    uncoded.mkdir(parents=True)
    coded_strm=coded/"SSIS-123.strm"
    uncoded_strm=uncoded/"旅行记录.strm"
    coded_strm.write_text("http://ttd.test/playgy/1960000000000000001",encoding="utf-8")
    uncoded_strm.write_text("http://ttd.test/playgy/1960000000000000002",encoding="utf-8")
    cfg=AppConfig()
    cfg.scraper.strm_library_dir=str(root)
    cfg.mdcz.enabled=True
    cfg.mdcz.media_root="/mdcz/library"
    db=StateDatabase(tmp_path/"state.db")
    calls=[]
    class FakeMDCz:
        def __init__(self,config): pass
        def __enter__(self): return self
        def __exit__(self,*args): pass
        def test_connection(self): return {"ok":True}
        def map_path(self,path,local_root): return "/mdcz/library/有番号"
        def start_scrape(self,path):
            calls.append(("mdcz-submit",path))
            return {"task":{"id":"mdcz-job"},"duplicate":False}
        def wait_for_task(self,task_id,progress=None):
            (coded/"SSIS-123.nfo").write_text("<movie/>",encoding="utf-8")
            (coded/"poster.jpg").write_bytes(b"poster")
            return {"taskId":task_id,"status":"completed","errors":[]}
    class FakePipeline:
        def __init__(self,*args,**kwargs): pass
        def __enter__(self): return self
        def __exit__(self,*args): pass
        def run_outputs(self,mode,overwrite,progress):
            calls.append(("ffmpeg",mode))
            return {"total":1,"success":1,"skipped":0,"errors":0,"items":[]}
    monkeypatch.setattr(workflow,"MDCzClient",FakeMDCz)
    monkeypatch.setattr(workflow,"LocalStrmPipeline",FakePipeline)
    result=MetadataWorkflow(cfg,db).run(cloud_url_resolver=lambda fid:"https://cloud.test/video.mp4")
    assert result["confirmed"]
    assert result["mdcz"]["assets_complete"]
    assert result["ffmpeg"]["success"]==1
    assert calls==[("mdcz-submit","/mdcz/library/有番号"),("ffmpeg","uncoded")]
    assert db.get_strm_record(coded_strm)["status"]=="ok"


def test_strm_inventory_ignores_hidden_and_quarantine_folders(tmp_path):
    root=tmp_path/"media"
    active=root/"有番号"/"SSIS-123"
    quarantined=root/".ttd-strm-quarantine"/"QID-1"
    hidden=root/".cache"/"old"
    active.mkdir(parents=True)
    quarantined.mkdir(parents=True)
    hidden.mkdir(parents=True)
    (active/"SSIS-123.strm").write_text("http://ttd.test/playgy/1960000000000000001",encoding="utf-8")
    (quarantined/"SSIS-123.strm").write_text("http://ttd.test/playgy/1960000000000000002",encoding="utf-8")
    (hidden/"SSIS-123.strm").write_text("http://ttd.test/playgy/1960000000000000003",encoding="utf-8")
    cfg=AppConfig()
    cfg.scraper.strm_library_dir=str(root)
    inventory=MetadataWorkflow(cfg,StateDatabase(tmp_path/"state.db")).inventory()
    assert inventory["total"]==1
    assert inventory["coded"]==1


def test_inventory_respects_mdc_z_follow_video_assets_in_shared_folder(tmp_path):
    root=tmp_path/"media"
    folder=root/"有番号"/"SSIS-123"
    folder.mkdir(parents=True)
    first=folder/"SSIS-123.strm"
    second=folder/"SSIS-123-alt.strm"
    first.write_text("http://ttd.test/playgy/1960000000000000001",encoding="utf-8")
    second.write_text("http://ttd.test/playgy/1960000000000000002",encoding="utf-8")
    # Fixed folder-level artwork must not be attributed to both files.
    (folder/"movie.nfo").write_text("<movie/>",encoding="utf-8")
    (folder/"poster.jpg").write_bytes(b"shared-poster")
    cfg=AppConfig()
    cfg.scraper.strm_library_dir=str(root)
    db=StateDatabase(tmp_path/"state.db")
    inventory=MetadataWorkflow(cfg,db).inventory()
    assert sum(item["status"]=="ready" for item in inventory["items"])==0
    (folder/"SSIS-123.nfo").write_text("<movie/>",encoding="utf-8")
    (folder/"SSIS-123-poster.jpg").write_bytes(b"per-video-poster")
    inventory=MetadataWorkflow(cfg,db).inventory()
    by_name={Path(item["path"]).name:item for item in inventory["items"]}
    assert by_name["SSIS-123.strm"]["status"]=="ready"
    assert by_name["SSIS-123-alt.strm"]["status"]!="ready"
