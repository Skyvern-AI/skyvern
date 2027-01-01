"""A stand-in for skyvern-assist-helper that speaks the same stdin/stdout protocol on any OS, for tests and demos.

It draws a synthetic desktop, checks every input against the latest frame_id the way the real helper does, and can
emit scripted events: `--events human_input@2,resume@3,stop@5` sends each event right after that many inputs, and
`stop@confirm` right after a confirm request. `--refuse stale_frame@2` refuses the second input attempt with that error.
`voice:<words>@N` sends a push-to-talk transcript, and `--say <words>` is what the listen op hears.
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import os
import sys
import time
from typing import Any

from PIL import Image, ImageDraw

INPUT_KINDS = frozenset({"click", "type", "key", "scroll", "drag", "move", "left_mouse", "wait"})


class FakeDesktop:
    def __init__(self, args: argparse.Namespace) -> None:
        self.width, self.height, self.dpi = args.width, args.height, args.dpi
        self.panel, self.confirm_answer = args.panel, args.confirm == "allow"
        self.say: str = args.say
        self.events = parse_events(args.events)
        self.refusals = parse_refusals(args.refuse)
        self.hold_confirm = args.confirm == "hold"
        self.attempts = 0
        self.record: str | None = args.record
        self.frames, self.inputs = 0, 0
        self.frame_requests = 0
        self.locked_frames = {int(n) for n in args.locked_frames.split(",") if n.strip()}
        self.frame_id: str | None = None
        self.paused = False
        self.typed: list[str] = []
        self.last_action = "none"
        self.pending_confirm: str | None = None

    def emit(self, message: dict[str, Any]) -> None:
        sys.stdout.write(json.dumps(message) + "\n")
        sys.stdout.flush()

    def note(self, entry: dict[str, Any]) -> None:
        print(json.dumps(entry), file=sys.stderr, flush=True)
        if self.record is not None:
            with open(self.record, "a", encoding="utf-8") as record:
                record.write(json.dumps(entry) + "\n")

    def frame(self, max_width: int) -> dict[str, Any]:
        self.frames += 1
        self.frame_id = f"f{self.frames}"
        self.note({"frame": self.frame_id, "paused": self.paused})
        image_width = min(self.width, max_width)
        scale = self.width / image_width
        image_height = round(self.height / scale)
        image = Image.new("RGB", (image_width, image_height), (236, 239, 244))
        draw = ImageDraw.Draw(image)
        draw.rectangle((0, 0, image_width, 24), fill=(40, 44, 52))
        draw.text((10, 6), "Fake desktop (skyvern assist --fake)", fill=(255, 255, 255))
        draw.rectangle((40, 60, image_width - 40, 120), outline=(90, 90, 90), fill=(255, 255, 255))
        draw.text((50, 82), "Text field: " + "".join(self.typed)[-80:], fill=(0, 0, 0))
        draw.rectangle((40, 140, 200, 180), fill=(30, 110, 230))
        draw.text((80, 154), "Send", fill=(255, 255, 255))
        draw.text((40, 200), f"frame {self.frame_id}  last action: {self.last_action}", fill=(60, 60, 60))
        buffer = io.BytesIO()
        image.save(buffer, format="JPEG", quality=80)
        return {
            "frame_id": self.frame_id,
            "jpeg_base64": base64.b64encode(buffer.getvalue()).decode(),
            "width": image_width,
            "height": image_height,
            "scale": scale,
        }

    def input(self, frame_id: object, action: dict[str, Any]) -> str | None:
        self.attempts += 1
        if refusal := self.refusals.get(self.attempts):
            self.paused = self.paused or refusal == "paused"
            return refusal
        if self.paused:
            return "paused"
        if not frame_id or frame_id != self.frame_id:
            return "stale_frame"
        if action.get("kind") not in INPUT_KINDS:
            return "invalid_action"
        if action["kind"] == "wait":
            time.sleep(min(float(action.get("seconds") or 0), 30))
        if action["kind"] == "type":
            self.typed.append(str(action.get("text") or ""))
        self.inputs += 1
        self.last_action = action["kind"]
        self.note({"input": action, "frame_id": frame_id})
        return None

    def after_input(self) -> None:
        for event in self.events.pop(self.inputs, []):
            if event == "human_input":
                self.paused = True
            elif event == "resume":
                self.paused = False
            self.emit_event(event)

    def emit_event(self, event: str) -> None:
        if event == "crash":
            sys.stdout.flush()
            os._exit(3)
        if event.startswith("voice:"):
            self.emit({"event": "voice", "state": "start"})
            self.emit({"event": "voice", "state": "final", "text": event.removeprefix("voice:")})
        else:
            self.emit({"event": event})

    def handle(self, request: dict[str, Any]) -> bool:
        op, request_id = request.get("op"), request.get("id")
        reply: dict[str, Any] = {"id": request_id, "ok": True}
        if op == "hello":
            reply.update(
                version="fake-1",
                os="macos",
                screen_recording=True,
                accessibility=True,
                width=self.width,
                height=self.height,
                dpi=self.dpi,
                voice=True,
                voice_key="right_option",
            )
        elif op == "frame":
            self.frame_requests += 1
            if self.frame_requests in self.locked_frames:
                self.note({"frame": "locked"})
                reply = {"id": request_id, "ok": False, "error": "locked"}
            else:
                reply.update(self.frame(int(request.get("max_width") or 1280)))
        elif op == "input":
            error = self.input(request.get("frame_id"), request.get("action") or {})
            if error:
                reply = {"id": request_id, "ok": False, "error": error}
            self.emit(reply)
            if not error:
                self.after_input()
            return True
        elif op == "status":
            self.note({"status": request.get("state"), "text": request.get("text")})
        elif op == "confirm":
            self.note({"confirm": request.get("text")})
            for event in self.events.pop("confirm", []):
                self.emit({"event": event})
            if self.hold_confirm:
                self.pending_confirm = request_id
                return True
            if not self.panel:
                reply = {"id": request_id, "ok": False, "error": "no_panel"}
            else:
                reply["allowed"] = self.confirm_answer
        elif op == "listen":
            self.note({"listen": request.get("max_seconds")})
            reply.update(text=self.say, reason="silence")
        elif op == "mic":
            self.note({"mic": request.get("on")})
        elif op == "dismiss":
            self.note({"dismissed": True})
            if self.pending_confirm is not None:
                self.emit({"id": self.pending_confirm, "ok": True, "allowed": False})
                self.pending_confirm = None
        elif op == "pause":
            self.paused = True
        elif op == "resume":
            self.paused = False
            self.note({"resumed": True})
        elif op == "bye":
            self.note({"bye": True})
            self.emit(reply)
            return False
        else:
            reply = {"id": request_id, "ok": False, "error": "unknown_op"}
        self.emit(reply)
        return True


def parse_events(spec: str) -> dict[int | str, list[str]]:
    events: dict[int | str, list[str]] = {}
    for item in filter(None, (part.strip() for part in spec.split(","))):
        name, _, after = item.partition("@")
        events.setdefault(after if after == "confirm" else int(after or 0), []).append(name)
    return events


def parse_refusals(spec: str) -> dict[int, str]:
    refusals: dict[int, str] = {}
    for item in filter(None, (part.strip() for part in spec.split(","))):
        code, _, attempt = item.partition("@")
        refusals[int(attempt)] = code
    return refusals


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--width", type=int, default=2880)
    parser.add_argument("--height", type=int, default=1800)
    parser.add_argument("--dpi", type=int, default=144)
    parser.add_argument("--panel", action="store_true", help="Answer confirm itself instead of no_panel.")
    parser.add_argument("--confirm", choices=("allow", "deny", "hold"), default="allow", help="hold waits for dismiss.")
    parser.add_argument("--refuse", default="", help="Refuse input attempts, e.g. stale_frame@2,paused@3")
    parser.add_argument(
        "--events", default="", help="Events to emit after N inputs, e.g. human_input@2,resume@3 (crash exits)"
    )
    parser.add_argument("--say", default="", help="What the listen op hears.")
    parser.add_argument("--locked-frames", default="", help="Frame requests that answer locked, e.g. 2,3,4")
    parser.add_argument("--record", help="Append every input and status to this JSONL file.")
    args = parser.parse_args(argv)
    desktop = FakeDesktop(args)
    for event in desktop.events.pop(0, []):
        desktop.emit_event(event)
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            request = json.loads(line)
        except ValueError:
            continue
        if not desktop.handle(request):
            break
    return 0


if __name__ == "__main__":
    sys.exit(main())
