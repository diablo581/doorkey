import pytest
from pydantic import ValidationError

from app import schemas


@pytest.mark.parametrize("reader_type", ["wiegand", "osdp"])
def test_claim_accepts_known_reader_types(reader_type):
    assert schemas.ClaimIn(reader_type=reader_type).reader_type == reader_type


def test_claim_defaults_to_wiegand():
    assert schemas.ClaimIn().reader_type == "wiegand"


@pytest.mark.parametrize("reader_type", ["OSDP", "rs485", "", "wiegand26"])
def test_claim_rejects_unknown_reader_types(reader_type):
    with pytest.raises(ValidationError):
        schemas.ClaimIn(reader_type=reader_type)
