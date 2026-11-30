"""Emby / Jellyfin NFO XML generator optimized for Emby NFO Reader Priority mode."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Iterable, Optional
from xml.etree import ElementTree as ET

from avmedia.scraper.models import MovieMetadata


def _add_text(parent: ET.Element, tag: str, value: Optional[str]) -> Optional[ET.Element]:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    elem = ET.SubElement(parent, tag)
    elem.text = text
    return elem


def _serialize_movie_xml(root: ET.Element) -> str:
    ET.indent(root, space="  ")
    body = ET.tostring(root, encoding="unicode", xml_declaration=False)
    return '<?xml version="1.0" encoding="utf-8" standalone="yes"?>\n' + body + "\n"


def build_coded_nfo_xml(
    meta: MovieMetadata,
    *,
    title_template: str = "{code} {title}",
    lockdata: bool = False,
    extra_tags: Optional[Iterable[str]] = None,
) -> str:
    """Build Emby-compatible `<movie>` NFO XML for a coded AV video."""
    meta.ensure_year()
    root = ET.Element("movie")

    primary_actor = meta.actors[0].name if meta.actors else ""
    raw_title = meta.title or meta.code
    # Avoid duplicating code if raw_title already begins with meta.code
    clean_title = raw_title
    if clean_title.upper().startswith(meta.code.upper()):
        clean_title = clean_title[len(meta.code) :].strip(" -_[]【】")

    rendered_title = title_template.format(
        code=meta.code,
        title=clean_title or meta.code,
        actor=primary_actor,
    ).strip()

    _add_text(root, "plot", meta.plot or clean_title or rendered_title)
    _add_text(root, "outline", meta.outline or clean_title)
    _add_text(root, "lockdata", "true" if lockdata else "false")
    _add_text(root, "dateadded", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    _add_text(root, "title", rendered_title)
    _add_text(root, "originaltitle", meta.original_title or raw_title)
    _add_text(root, "sorttitle", meta.code)
    _add_text(root, "num", meta.code)

    if meta.rating is not None:
        _add_text(root, "rating", f"{meta.rating:.1f}")
    _add_text(root, "year", meta.year)
    _add_text(root, "mpaa", "NC-17")
    _add_text(root, "customrating", "JP-18+")
    _add_text(root, "premiered", meta.release_date)
    _add_text(root, "releasedate", meta.release_date)
    if meta.runtime is not None and meta.runtime > 0:
        _add_text(root, "runtime", str(meta.runtime))

    _add_text(root, "director", meta.director)
    _add_text(root, "studio", meta.studio or meta.label)
    _add_text(root, "maker", meta.studio)
    _add_text(root, "label", meta.label)

    if meta.series:
        set_el = ET.SubElement(root, "set")
        _add_text(set_el, "name", meta.series)

    # Genres & Tags
    seen_genres: set[str] = set()
    for g in meta.genres:
        g_clean = g.strip()
        if g_clean and g_clean not in seen_genres:
            _add_text(root, "genre", g_clean)
            seen_genres.add(g_clean)

    all_tags = list(meta.tags) + list(meta.genres)
    if meta.series:
        all_tags.append(meta.series)
    if meta.studio:
        all_tags.append(meta.studio)
    if extra_tags:
        all_tags.extend(extra_tags)

    seen_tags: set[str] = set()
    for t in all_tags:
        t_clean = t.strip()
        if t_clean and t_clean not in seen_tags:
            _add_text(root, "tag", t_clean)
            seen_tags.add(t_clean)

    # Actors
    for actor in meta.actors:
        if not actor.name.strip():
            continue
        actor_el = ET.SubElement(root, "actor")
        _add_text(actor_el, "name", actor.name.strip())
        _add_text(actor_el, "type", "Actor")
        if actor.role:
            _add_text(actor_el, "role", actor.role)
        if actor.thumb_url:
            _add_text(actor_el, "thumb", actor.thumb_url)

    # Unique IDs (Emby uses uniqueid for deduplication & identification)
    uid = ET.SubElement(root, "uniqueid", {"type": "num", "default": "true"})
    uid.text = meta.code
    if meta.source:
        src_uid = ET.SubElement(root, "uniqueid", {"type": meta.source.split("+")[0]})
        src_uid.text = meta.code

    return _serialize_movie_xml(root)


def build_uncoded_nfo_xml(
    *,
    title: str,
    unique_key: str,
    default_plot: str = "未知",
    pending_tag: str = "待人工完善",
    lockdata: bool = False,
    reverse_search_hint: bool = True,
    media_info: Optional[dict] = None,
) -> str:
    """Build Emby-compatible basic `<movie>` NFO XML for an uncoded video."""
    root = ET.Element("movie")

    plot_text = default_plot
    if reverse_search_hint and plot_text:
        plot_text = f"{plot_text}（已标记为{pending_tag}，可通过 whos.tv / SauceNAO 识图补全番号）"

    if plot_text:
        _add_text(root, "plot", plot_text)
    else:
        ET.SubElement(root, "plot")

    _add_text(root, "lockdata", "true" if lockdata else "false")
    _add_text(root, "dateadded", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    _add_text(root, "title", title.strip() or unique_key)
    _add_text(root, "originaltitle", title.strip() or unique_key)
    _add_text(root, "sorttitle", unique_key)
    _add_text(root, "mpaa", "NC-17")
    _add_text(root, "genre", "无番号")
    if pending_tag:
        _add_text(root, "tag", pending_tag)
    _add_text(root, "tag", "无番号")

    if media_info:
        duration = media_info.get("duration_sec")
        if duration:
            _add_text(root, "runtime", str(max(1, round(float(duration) / 60))))
        fileinfo = ET.SubElement(root, "fileinfo")
        details = ET.SubElement(fileinfo, "streamdetails")
        if media_info.get("width") or media_info.get("height") or media_info.get("video_codec"):
            video = ET.SubElement(details, "video")
            _add_text(video, "codec", media_info.get("video_codec"))
            _add_text(video, "width", media_info.get("width"))
            _add_text(video, "height", media_info.get("height"))
            _add_text(video, "bitrate", media_info.get("bit_rate"))
        if media_info.get("audio_codec"):
            audio = ET.SubElement(details, "audio")
            _add_text(audio, "codec", media_info.get("audio_codec"))
            _add_text(audio, "channels", media_info.get("audio_channels"))
            _add_text(audio, "samplingrate", media_info.get("sample_rate"))

    uid = ET.SubElement(root, "uniqueid", {"type": "local", "default": "true"})
    uid.text = unique_key

    return _serialize_movie_xml(root)


def write_nfo_file(
    xml_content: str,
    nfo_path: str | Path,
    *,
    also_write_movie_nfo: bool = False,
) -> Path:
    """Write XML NFO to disk (`<strm_stem>.nfo`) and optionally `movie.nfo`."""
    target = Path(nfo_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(xml_content, encoding="utf-8")

    if also_write_movie_nfo and target.name.lower() != "movie.nfo":
        movie_nfo = target.parent / "movie.nfo"
        movie_nfo.write_text(xml_content, encoding="utf-8")

    return target
