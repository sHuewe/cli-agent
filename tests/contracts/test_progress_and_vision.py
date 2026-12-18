"""Real SDK status and explicit workspace vision tool contracts."""
from __future__ import annotations

import base64

import pytest

from .harness import call, calls, contains, offered


@pytest.mark.parametrize("decision", [True, False])
async def test_workspace_vision_uses_approved_model_and_only_text_reaches_main(contract, decision):
    data = b"\x89PNG\r\n\x1a\n" + b"synthetic-image-marker"
    (contract.workspace / "screen.png").write_bytes(data)
    image_url = "data:image/png;base64," + base64.b64encode(data).decode()
    tool = "os__analyze_image"
    extracted = "EXTRACTED-IMAGE-FACT-708"
    contract.project(extra='[vision]\nenabled = true\nmodel = "contract-vision"\n')

    async def approve(name, arguments):
        assert name == tool
        assert arguments["path"] == "screen.png"
        return decision

    def request(req):
        assert tool in offered(req)
        assert req["model"] == "contract-model"
        return calls(call(tool, {"path": "screen.png", "question": "Describe this screenshot"}))

    def vision(req):
        assert req["model"] == "contract-vision"
        assert not offered(req)
        assert contains(req, image_url)
        assert contains(req, "Describe this screenshot")
        return extracted

    def main(req):
        assert req["model"] == "contract-model"
        assert not contains(req, image_url)
        assert contains(req, extracted) is decision
        return "finished"

    def followup(req):
        assert not contains(req, image_url)
        return "follow-up"

    contract.provider.script(request)
    if decision:
        contract.provider.script(vision)
    contract.provider.script(main, followup)
    async with contract.builder(workspace_access="read").with_approval_callback(approve).build() as agent:
        result = await agent.ask("Inspect screenshot")
        assert result.answer == "finished"
        assert (await agent.ask("Follow up")).answer == "follow-up"
    assert any(t.name == tool and t.status == ("success" if decision else "denied")
               for t in result.tool_calls)


@pytest.mark.parametrize("decision", [True, False])
async def test_sdk_status_events_are_balanced_correlated_and_metadata_only(contract, decision):
    secret = "PRIVATE-TOOL-ARGUMENT-708"
    tool = "os__write_file"
    target = contract.workspace / "status.txt"
    seen = []

    async def on_event(event):
        seen.append(event)

    async def approve(name, arguments):
        assert name == tool and arguments["content"] == secret
        assert not target.exists()
        return decision

    contract.provider.script(calls(call(tool, {"path": target.name, "content": secret})), "done", "next")
    async with (contract.builder(workspace_access="write")
                .with_approval_callback(approve).with_event_callback(on_event).build()) as agent:
        first = await agent.ask("Write a file")
        second = await agent.ask("Next request")
    assert target.exists() is decision
    if decision:
        assert target.read_text() == secret
    assert first.events[0].run_id != second.events[0].run_id
    assert seen == [*first.events, *second.events]
    events = [e for e in first.events if e.tool == tool]
    start, = [e for e in events if e.type == "tool_started"]
    end, = [e for e in events if e.type == "tool_finished"]
    assert start.call_id == end.call_id
    assert end.status == ("success" if decision else "denied")
    assert [e.type for e in events if e.type.startswith("approval_")] == [
        "approval_requested", "approval_decided",
    ]
    assert secret not in repr(seen)


async def test_image_reextraction_only_resends_selected_original_and_reset_revokes_access(contract):
    import json

    from cli_agent.sdk import ImageAttachment

    images = [b"\x89PNG\r\n\x1a\n" + marker for marker in (b"first-image", b"second-image")]
    urls = ["data:image/png;base64," + base64.b64encode(data).decode() for data in images]
    tool = "agent__request_image_extraction"
    initial = "INITIAL-VISUAL-OBSERVATION-708"
    refined = "REFINED-VISUAL-OBSERVATION-708"
    refs = []
    contract.project(extra='[vision]\nenabled = true\nmodel = "contract-vision"\n')

    def no_images(req):
        assert not any(contains(req, url) for url in urls)

    def extract(req):
        assert req["model"] == "contract-vision"
        assert not offered(req)
        assert all(contains(req, url) for url in urls)
        # Capture host-issued references, in attachment order, from the
        # actual wire payload rather than deriving private archive IDs.
        message = req["messages"][-1]
        text = next(part["text"] for part in message["content"] if part["type"] == "text")
        refs.extend(json.loads(text)["image_refs_in_order"])
        assert len(refs) == 2 and refs[0] != refs[1]
        return initial

    def first_main(req):
        no_images(req)
        assert contains(req, initial) and all(contains(req, ref) for ref in refs)
        assert tool in offered(req)
        return "first answer"

    def forged(req):
        no_images(req)
        unknown = "IMG-" + "0" * 24
        assert unknown not in refs
        return calls(call(tool, {"image_ref": unknown, "question": "Inspect nonexistent image"}))

    def valid(req):
        no_images(req)
        assert contains(req, "Original image is no longer available")
        return calls(call(tool, {"image_ref": refs[1], "question": "Inspect second image"}))

    def reextract(req):
        assert req["model"] == "contract-vision"
        assert not offered(req)
        assert not contains(req, urls[0])
        assert contains(req, urls[1])
        assert contains(req, "Inspect second image")
        return refined

    def final(req):
        no_images(req)
        assert contains(req, refined)
        return "refined answer"

    def after_reset(req):
        no_images(req)
        assert tool not in offered(req)
        assert not any(contains(req, ref) for ref in refs)
        assert not contains(req, initial) and not contains(req, refined)
        return calls(call(tool, {"image_ref": refs[1], "question": "Try old image"}))

    def rejected(req):
        no_images(req)
        assert not contains(req, refined)
        return "reset answer"

    contract.provider.script(extract, first_main, forged, valid, reextract, final, after_reset, rejected)
    async with contract.builder().build() as agent:
        result = await agent.ask("Inspect both images", images=[
            ImageAttachment("image/png", data) for data in images
        ])
        assert result.answer == "first answer"
        next_result = await agent.ask("Inspect more closely")
        assert next_result.answer == "refined answer"
        assert sum(e.type == "model_started" and e.phase == "image_extraction"
                   for e in next_result.events) == 1
        await agent.reset_history()
        assert (await agent.ask("New task")).answer == "reset answer"
    assert sum(contains(req, urls[0]) for req in contract.provider.requests) == 1
    assert sum(contains(req, urls[1]) for req in contract.provider.requests) == 2
