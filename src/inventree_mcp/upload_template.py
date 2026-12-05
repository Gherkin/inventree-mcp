"""inventree-label-upload: put a label template's HTML source on the instance.

Template sources live on the instance, not in this repo. This command is for an
agent (or a person) writing or changing a template locally:

  inventree-label-upload FILE --pk 17
      replace the source of template 17 (PATCH /api/label/template/17/)
  inventree-label-upload FILE --name NAME --model-type stocklocation --width 55.15 --height 58.928
      create a new template (POST /api/label/template/)

Then check the result with the preview_label tool. Uses the same INVENTREE_URL
and token file as the MCP server.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any

from .client import InvenTreeClient, InvenTreeError
from .config import ConfigError, load_config

UPLOAD_TIMEOUT_SECONDS = 60.0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="inventree-label-upload",
        description="Upload a label template HTML file to InvenTree: replace one (--pk) or create one (--name ...).",
    )
    parser.add_argument("file", type=Path, help="the template's HTML source")
    parser.add_argument("--pk", type=int, help="template to replace")
    parser.add_argument("--name", help="new template: name")
    parser.add_argument("--model-type", help="new template: stockitem, stocklocation, part, ...")
    parser.add_argument("--width", type=float, help="new template: width in mm")
    parser.add_argument("--height", type=float, help="new template: height in mm")
    parser.add_argument("--description", default="", help="new template: description")
    args = parser.parse_args(argv)
    new_fields = {"--name": args.name, "--model-type": args.model_type, "--width": args.width, "--height": args.height}
    if args.pk is not None:
        given = [k for k, v in new_fields.items() if v is not None]
        if given or args.description:
            parser.error(f"--pk replaces only the file; leave out {', '.join(given) or '--description'}")
    else:
        missing = [k for k, v in new_fields.items() if v is None]
        if missing:
            parser.error(f"give --pk to replace a template, or {', '.join(missing)} to create one")
    if not args.file.is_file():
        parser.error(f"no such file: {args.file}")
    return args


async def upload(client: InvenTreeClient, args: argparse.Namespace) -> dict[str, Any]:
    files = {"template": (args.file.name, args.file.read_bytes(), "text/html")}
    if args.pk is not None:
        method, path, data = "PATCH", f"/api/label/template/{args.pk}/", None
    else:
        method, path = "POST", "/api/label/template/"
        data = {
            "name": args.name,
            "description": args.description,
            "model_type": args.model_type,
            "width": str(args.width),
            "height": str(args.height),
        }
    t = await client.request(method, path, data=data, files=files, timeout=UPLOAD_TIMEOUT_SECONDS)
    keys = ("pk", "name", "model_type", "template", "revision", "width", "height")
    return {k: t.get(k) for k in keys}


async def _main(args: argparse.Namespace) -> int:
    try:
        client = InvenTreeClient(load_config())
    except ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 1
    try:
        result = await upload(client, args)
    except InvenTreeError as exc:
        print(f"upload failed: {exc}", file=sys.stderr)
        return 1
    finally:
        await client.aclose()
    print(json.dumps(result, ensure_ascii=False))
    return 0


def main(argv: list[str] | None = None) -> None:
    sys.exit(asyncio.run(_main(parse_args(argv))))


if __name__ == "__main__":
    main()
