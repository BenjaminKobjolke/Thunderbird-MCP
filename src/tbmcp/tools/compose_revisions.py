"""Saved-draft tools: preview, read, update and send one reviewed revision."""

# Tool signatures must evaluate at definition time so Gate(...) produces a real
# Annotated[Consent, Resolve(...)] rather than a string the SDK re-evaluates.

from typing import Any, Literal

from ..errors import UsageError
from ..preview import draft_preview
from ..safety import MUTATING, OUTBOUND, Gate, guard_write, require
from ..server import Registrar
from ._common import call
from .compose_fields import (
    SignatureMode,
    _addresses,
    _attachments,
    _details,
    _request_key,
    _require_signatures,
)


def register(reg: Registrar) -> None:
    @reg.read_tool(title="Preview a proposed or saved draft")
    async def mail_draft_preview(
        message_id: int | None = None,
        draft_ref: str | None = None,
        subject: str | None = None,
        body: str | None = None,
        to: list[str] | None = None,
        cc: list[str] | None = None,
        bcc: list[str] | None = None,
        is_html: bool | None = None,
        attachments: list[str] | None = None,
        identity_id: str | None = None,
        signature_mode: SignatureMode | None = None,
        expected_identity_id: str | None = None,
    ) -> dict[str, Any]:
        """Review recipients, sender, content, signature, files and warnings without saving.

        Supply a message_id or draft_ref to inspect a saved revision, or new draft
        fields to predict the signature and check attachment paths without opening
        a composer. expected_identity_id checks the sender in either case.
        """
        if message_id is not None or draft_ref is not None:
            if any(
                field is not None
                for field in (
                    subject,
                    body,
                    to,
                    cc,
                    bcc,
                    is_html,
                    attachments,
                    identity_id,
                    signature_mode,
                )
            ):
                raise UsageError("Pass saved draft references or proposed fields, not both.")
            data = await mail_draft_get(message_id=message_id, draft_ref=draft_ref)
            return await draft_preview(data, saved=True, expected_identity=expected_identity_id)
        data = _details(
            subject=subject,
            body=body,
            to=to,
            cc=cc,
            bcc=bcc,
            is_html=bool(is_html),
            attachments=attachments,
            identity_id=identity_id,
        )
        data["signatureMode"] = signature_mode or "auto"
        return await draft_preview(data, saved=False, expected_identity=expected_identity_id)

    @reg.read_tool(title="Read a saved draft")
    async def mail_draft_get(
        message_id: int | None = None,
        draft_ref: str | None = None,
    ) -> dict[str, Any]:
        """Read a saved draft and its revision without opening a composer.

        Pass exactly one reference. Protected or oversized drafts return metadata
        with editable=false; a preview must never be used as a replacement body.
        Unsaved changes in an open Thunderbird window are not this saved snapshot.
        """
        if (message_id is None) == (draft_ref is None):
            raise UsageError("Pass exactly one of message_id or draft_ref.")
        if message_id is not None and message_id < 0:
            raise UsageError("message_id must be a non-negative integer.")
        if draft_ref is not None and not draft_ref.strip():
            raise UsageError("draft_ref cannot be empty.")
        params = {"messageId": message_id} if message_id is not None else {"draftRef": draft_ref}
        return await call("daemon.drafts.get", params, timeout=120.0)

    @reg.write_tool(title="Update a saved draft", annotations=MUTATING, interactive=False)
    async def mail_draft_update(
        draft_ref: str,
        expected_revision: str,
        request_key: str,
        changes: dict[str, Any] | None = None,
        subject: str | None = None,
        body: str | None = None,
        to: list[str] | None = None,
        cc: list[str] | None = None,
        bcc: list[str] | None = None,
        add_attachments: list[str] | None = None,
        remove_attachment_refs: list[str] | None = None,
        signature_mode: Literal["preserve", "add", "replace"] = "preserve",
    ) -> dict[str, Any]:
        """Update the saved draft only if its reviewed revision is still current.

        Omitted fields stay unchanged; an empty recipient list clears that field.
        Supply authored text in the existing format. Preserve keeps the saved
        signature and warns if absent. Use signature_mode="add" to insert a missing
        account signature, or "replace" for the entire body including quotes and
        signature. Sender identity cannot change. If the user's composer is open,
        return DRAFT_BUSY and leave the window for the user to save or close.
        Reuse request_key to retrieve an operation without applying it twice.
        `changes` accepts subject, body, to, cc, bcc, add_attachments and
        remove_attachment_refs. Separate fields are aliases; use one form only.
        """
        guard_write("update drafts")
        if not draft_ref.strip() or not expected_revision.strip():
            raise UsageError("draft_ref and expected_revision are required; call mail_draft_get.")
        if changes is not None:
            if any(
                value is not None
                for value in (subject, body, to, cc, bcc, add_attachments, remove_attachment_refs)
            ):
                raise UsageError("Use changes or the separate change fields, not both.")
            aliases = {
                "addAttachments": "add_attachments",
                "removeAttachmentRefs": "remove_attachment_refs",
            }
            normalised = {}
            for key, value in changes.items():
                key = aliases.get(key, key)
                if (
                    key
                    not in {
                        "subject",
                        "body",
                        "to",
                        "cc",
                        "bcc",
                        "add_attachments",
                        "remove_attachment_refs",
                    }
                    or key in normalised
                ):
                    raise UsageError("changes contains an unsupported or duplicate field.")
                if key in {"subject", "body"}:
                    if not isinstance(value, str):
                        raise UsageError(f"changes.{key} must be a string.")
                elif not isinstance(value, list) or any(
                    not isinstance(item, str) for item in value
                ):
                    raise UsageError(f"changes.{key} must be a list of strings.")
                normalised[key] = value
            subject, body = normalised.get("subject"), normalised.get("body")
            to, cc, bcc = (normalised.get(key) for key in ("to", "cc", "bcc"))
            add_attachments = normalised.get("add_attachments")
            remove_attachment_refs = normalised.get("remove_attachment_refs")
        changes = {}
        for name, value in (("subject", subject), ("body", body)):
            if value is not None:
                changes[name] = value
        if body is not None and len(body) > 200_000:
            raise UsageError("body exceeds 200000 characters; edit this draft in Thunderbird.")
        for name, values in (("to", to), ("cc", cc), ("bcc", bcc)):
            if values is not None:
                changes[name] = _addresses(values, field=name) or []
        if add_attachments:
            changes["addAttachments"] = _attachments(add_attachments)
        if remove_attachment_refs:
            if any(not value.strip() for value in remove_attachment_refs):
                raise UsageError("remove_attachment_refs must contain non-empty references.")
            changes["removeAttachmentRefs"] = list(dict.fromkeys(remove_attachment_refs))
        if signature_mode == "replace" and body is None:
            raise UsageError('signature_mode="replace" requires body.')
        if not changes and signature_mode != "add":
            raise UsageError("Nothing to change; supply a draft field or attachment change.")
        key = _request_key(request_key, required=True)
        # Metadata-only updates never rewrite the body.
        signature_args = {}
        if body is not None or signature_mode == "add":
            await _require_signatures()
            signature_args["signatureMode"] = signature_mode
        return await call(
            "daemon.operations.submit",
            {
                "kind": "draft_update",
                "requestKey": key,
                "params": {
                    "draftRef": draft_ref,
                    "expectedRevision": expected_revision,
                    "changes": changes,
                    **signature_args,
                },
            },
            timeout=180.0,
        )

    @reg.write_tool(title="Send the reviewed saved draft", annotations=OUTBOUND)
    async def mail_draft_send(
        draft_ref: str,
        expected_revision: str,
        request_key: str,
        mode: Literal["send", "later"] = "send",
        confirm: bool = False,
        consent: Gate("send this saved draft from the user's account") = None,  # type: ignore[valid-type]
    ) -> dict[str, Any]:
        """Send exactly the saved draft revision the user reviewed, or queue it.

        A changed or open draft is refused. Reuse request_key after interruption;
        unknown means sending may have occurred and must not be retried with a new
        key. mode=later queues in Outbox, not at a scheduled date.
        """
        guard_write("send drafts")
        if not draft_ref.strip() or not expected_revision.strip():
            raise UsageError("draft_ref and expected_revision are required; call mail_draft_get.")
        key = _request_key(request_key, required=True)
        require(consent, "send this saved draft")
        return await call(
            "daemon.operations.submit",
            {
                "kind": "draft_send",
                "requestKey": key,
                "params": {
                    "draftRef": draft_ref,
                    "expectedRevision": expected_revision,
                    "mode": mode,
                },
            },
            timeout=240.0,
        )
