"""Verify that the bundled Fetch subprocess can turn public HTML into Markdown."""

import subprocess
import sys
from pathlib import Path

from mcp_server_fetch import simplify


executable = Path(sys.argv[1]).resolve(strict=True)
html = "<html><head><title>Fetch smoke</title></head><body><main><h1>Packaging test</h1><p>Verified plain text.</p></main></body></html>"
result = subprocess.run(
    [str(executable), "-P", "-c", simplify.WORKER_BOOTSTRAP, str(Path(simplify.__file__).parent),
     str(simplify.OUTPUT_LIMIT_BYTES), str(simplify.MEMORY_LIMIT_BYTES)],
    input=simplify._frame([html, None, None]).encode(), capture_output=True, timeout=30, check=True,
)
parts = simplify._unframe(result.stdout.decode(), 3)
if not parts or not parts[0] or "Verified plain text" not in parts[0]:
    raise SystemExit("Packaged Fetch did not simplify the HTML")
print("Packaged Fetch HTML simplification passed")
