"""Log one sanitized outcome for each atomic registration, including failed previews."""

import logging
import sys
from dataclasses import dataclass, field

from kora_mcp.core.errors import GatewayError


@dataclass
class Registration:
    operation: str
    request_id: str = "-"
    dry_run: bool = False
    submitted: int | None = None
    cli: bool = False
    counts: dict[str, int] = field(init=False, default_factory=dict)

    def __enter__(self):
        return self

    def inputs(self, data: dict) -> None:
        # Called only after the YAML root or discovery structure is known.
        self.submitted = sum(len(items) for items in data.values())

    def complete(self, result: dict) -> dict:
        # Never retain the preview token, configuration, differences or affected names.
        self.counts = {key: result[key] for key in ("created", "updated", "skipped")}
        if "deleted" in result:
            self.counts["deleted"] = result["deleted"]
        return result

    def __exit__(self, exc_type, exc, traceback):
        # Only a completed transaction can report writes or skips. If parsing
        # failed before we could count records, count the rejected batch once.
        success = exc_type is None and bool(self.counts)
        unit = "record" if success or self.submitted else "batch"
        failed, code = 0, "-"
        if not success:
            self.counts.clear()
            failed = self.submitted or 1
            code = exc.code if isinstance(exc, GatewayError) else "REGISTRATION_FAILED"
        message = (
            f"request_id={self.request_id} registration={self.operation} dry_run={str(self.dry_run).lower()} "
            f"unit={unit} created={self.counts.get('created', 0)} "
            f"updated={self.counts.get('updated', 0)} skipped={self.counts.get('skipped', 0)} "
            f"failed={failed} failure={code}"
        )
        if self.operation == "delete.tools":
            message += f" deleted={self.counts.get('deleted', 0)}"
        if self.cli:
            print(message, file=sys.stderr)
        else:
            logging.getLogger("kora_mcp").log(logging.INFO if success else logging.WARNING, message)
