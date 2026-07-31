from __future__ import annotations

import pytest

from lab.shared.correlation import public_request_correlation


def test_public_request_correlation_uses_the_pinned_domain_separated_vector() -> None:
    assert public_request_correlation("00" * 32) == (
        "interaction_4f8780aba923bd6222ebc81e2832a031df9397fa6230ca21fee6a8e9ee3cd077"
    )
    assert public_request_correlation("01" * 32) != public_request_correlation("00" * 32)


@pytest.mark.parametrize(
    "request_id",
    [
        "",
        "0" * 63,
        "0" * 65,
        "A" * 64,
        "g" * 64,
        b"0" * 64,
        None,
    ],
)
def test_public_request_correlation_rejects_non_private_request_ids(
    request_id: object,
) -> None:
    with pytest.raises(ValueError, match="64 lowercase hexadecimal"):
        public_request_correlation(request_id)  # type: ignore[arg-type]
