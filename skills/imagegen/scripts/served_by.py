#!/usr/bin/env python3
"""The subscription backend's runner: the vendored image_gen.py, saying what drew each image.

A claude-switch proxy draws each image from an image class, walking the class's members in order
until one draws. It names what it did in response headers:

    X-Switch-Class    the class it drew from (one value for the response)
    X-Switch-Member   per image, the member that drew it, comma-separated in the order of the
                      response's `data`, e.g. runway/gpt_image_2

The Images API has no field for either and the vendored script prints neither. How an image was
paid for is the proxy's business, so this runner never reads it. This runner loads
image_gen.py unmodified, hands it clients that make the same calls through the SDK's public
`with_raw_response` so the headers can be read, and after the script writes each image prints

    imagegen: <path> drawn by <member> in class <class>

leaving out the class when the proxy did not name it. A response without
X-Switch-Member prints no such line.

IMAGEGEN_CLASS, which the wrapper always sets (from --class, the environment or its default), names
the image class the proxy draws from; every call carries it as the request header X-Switch-Class,
so the request's model field never picks the class.

    served_by.py <image_gen.py arguments>
"""

from __future__ import annotations

import contextvars
import importlib.util
import os
import sys
import types

IMAGE_GEN = os.path.join(os.path.dirname(os.path.abspath(__file__)), "image_gen.py")

# What the last Images API answer drew each image with, as (member, class). A
# context variable, because generate-batch runs its jobs as concurrent tasks and each job reads
# back its own call's answer.
served = contextvars.ContextVar("served", default=())


def noted(raw):
    members = raw.headers.get("x-switch-member")
    if members is not None:
        drawn_class = raw.headers.get("x-switch-class", "")
        served.set(tuple((member, drawn_class) for member in members.split(",")))
    return raw.parse()


class Images:
    """`client.images` as the vendored script calls it, answered through `with_raw_response`."""

    def __init__(self, images):
        self.raw = images.with_raw_response

    def generate(self, **kwargs):
        return noted(self.raw.generate(**kwargs))

    def edit(self, **kwargs):
        return noted(self.raw.edit(**kwargs))


class AsyncImages(Images):
    async def generate(self, **kwargs):
        return noted(await self.raw.generate(**kwargs))


def main() -> int:
    spec = importlib.util.spec_from_file_location("image_gen", IMAGE_GEN)
    image_gen = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(image_gen)
    # The script makes its clients through these two, and generate, edit and generate-batch all
    # write their images through the third.
    create, create_async, write = image_gen._create_client, image_gen._create_async_client, image_gen._decode_write_and_downscale

    def write_and_say(images, outputs, **kwargs):
        # One image at a time, so an image written before a later one fails (an output that
        # already exists, without --force) is still named.
        drawn = served.get()
        for i, (image, path) in enumerate(zip(images, outputs)):
            write([image], [path], **kwargs)
            if i < len(drawn):
                member, drawn_class = drawn[i]
                line = f"imagegen: {path} drawn by {member}"
                line += f" in class {drawn_class}" if drawn_class else ""
                print(line, file=sys.stderr)

    image_class = os.environ.get("IMAGEGEN_CLASS", "")
    if not image_class:
        print("imagegen: served_by.py needs IMAGEGEN_CLASS, the image class every call names", file=sys.stderr)
        return 2

    def with_class(client):
        return client.with_options(default_headers={"X-Switch-Class": image_class})

    image_gen._create_client = lambda: types.SimpleNamespace(images=Images(with_class(create()).images))
    image_gen._create_async_client = lambda: types.SimpleNamespace(images=AsyncImages(with_class(create_async()).images))
    image_gen._decode_write_and_downscale = write_and_say
    # The script checks every size against gpt-image-2's rules, but on the proxy the class decides
    # what sizes it draws (a local model takes far smaller ones) and refuses one it can't, saying
    # what it accepts. So the class's answer stands, not the script's guess.
    image_gen._validate_size = lambda size, model: None
    sys.argv = [IMAGE_GEN, *sys.argv[1:]]
    return image_gen.main()


if __name__ == "__main__":
    raise SystemExit(main())
