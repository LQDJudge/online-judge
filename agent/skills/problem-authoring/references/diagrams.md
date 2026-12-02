# Generate diagrams with Matplotlib

Python 3, Matplotlib and NumPy are installed in the sandbox. The default backend is
`Agg`, so generate files without a display or `plt.show()`. The font/config cache
is writable under `/tmp/matplotlib` even though the image filesystem is read-only.

Use diagrams when they clarify a graph, geometry, grid, algorithm or data. Plot
from the task's real coordinates, edges or values; verify labels, direction,
scale, units and agreement with the statement. Prefer a concise legend and avoid
conveying meaning only through color. Use readable Vietnamese text with DejaVu
Sans, and Matplotlib mathtext for math labels; `text.usetex=True` requires an
external TeX installation that is not bundled.

Write the source script and output under `/workspace`. Save PNG at a practical
size (typically 150–200 DPI), with a light opaque background, tight bounds and
clear contrast; an opaque figure remains readable on the site's dark theme.
Inspect the generated image with the native `read` tool and fix clipping or
misleading geometry before uploading. Close figures after saving.

```python
import matplotlib.pyplot as plt

fig, ax = plt.subplots(figsize=(6, 4))
ax.plot([0, 1, 2], [0, 1, 0], marker="o")
ax.set_title("Minh họa đường đi")
ax.set_xlabel("Vị trí")
ax.set_ylabel("Giá trị")
fig.savefig("/workspace/diagram.png", dpi=180, bbox_inches="tight", facecolor="white")
plt.close(fig)
```

Use `upload_image(path="/workspace/diagram.png")` to upload the inspected image
into ordinary PageDown storage. It returns the actual URL, a Markdown snippet,
dimensions, size and SHA-256. The file lives under a fresh random identifier;
the URL has no per-problem or per-post access protection. No draft needs to exist
before uploading. Supported formats follow the site's PageDown configuration
(normally PNG/JPEG/WebP), with a default 5 MiB image limit. Resize/compress a large
plot rather than assuming the 100 MiB attachment limit applies to this tool.

Embed the returned URL with meaningful alt text in a problem, post or contest.
Save the content and re-read it to verify the URL. For a problem, follow current-
revision statement review and verification after saving the changed statement.
Do not invent links or embed `/workspace` paths: the workspace is temporary.
Never place hidden answers, private tests or unintended hints in an illustration.

If a problem file should use the existing permission-checked attachment flow,
create the problem first and use `upload_problem_attachment` instead. PageDown
images are durable content assets and are not deleted by temporary thread-upload
retention; do not claim their URLs expire after a few days.
