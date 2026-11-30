"""Owner receipts and the injected origin-verification boundary."""

from dataclasses import dataclass
import string
from typing import Protocol


@dataclass(frozen=True)
class Receipt:
    receipt_id: str
    typed_text: str
    origin_stamp: str
    named_digest: str
    created_at: str


class ReceiptVerifier(Protocol):
    def verify_origin(self, receipt: Receipt) -> bool:
        ...


def is_unambiguous_yes(typed_text: str) -> bool:
    if not isinstance(typed_text, str) or "?" in typed_text:
        return False
    answer = typed_text.strip().lower().rstrip(string.punctuation).rstrip()
    return answer in {
        "yes", "y", "approve", "approved", "go ahead", "do it",
        "yes do it", "yes go ahead", "yes approve",
    }
