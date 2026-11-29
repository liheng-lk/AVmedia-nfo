# 海报模糊自动调用集成说明

在 `avmedia/scraper/pipeline.py` 的海报保存逻辑后，添加以下调用即可自动模糊。

## 集成方式

在生成 `poster.jpg` 的代码之后添加：

```python
from avmedia.scraper.blur_hook import apply_poster_blur_if_enabled

# 海报保存完成后
apply_poster_blur_if_enabled(poster_path, self.scfg)
```

## 配置项

```yaml
scraper:
  enable_poster_blur: true
  poster_blur_radius: 15
  blur_overwrite_original: false
```

- `enable_poster_blur`：是否启用
- `poster_blur_radius`：模糊半径（建议 10-25）
- `blur_overwrite_original`：
  - `false`：生成 `poster_blur.jpg`，原图保留
  - `true`：直接覆盖原 `poster.jpg`

## 依赖

已包含在 `requirements.txt` 中：
```
Pillow>=10.3.0
```
