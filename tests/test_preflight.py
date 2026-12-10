"""MIME-wrapper repair of a PDF's bytes: only the known wrapper is cut, anything else stops."""

import hashlib

import pytest

from zotwise import preflight

CLEAN = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\ntrailer\n%%EOF\n"
WRAPPED = (b"--BOUND\r\nContent-Disposition: form-data; name=\"file\"; filename=\"x.pdf\"\r\n\r\n"
           + CLEAN.rstrip(b"\n") + b"\n\r\n--BOUND--\r\n")


def test_wrapped_pdf_is_detected_and_cut_to_the_pdf_with_checkable_records():
    assert preflight.is_mime_wrapped(WRAPPED) and not preflight.is_mime_wrapped(CLEAN)
    plan = preflight.plan_repair(WRAPPED)
    start, end = plan["keep"]
    assert WRAPPED[start:end] == CLEAN.rstrip(b"\n")
    leading, trailing = plan["stripped"]
    assert leading["where"] == "leading" and leading["offset"] == 0
    assert leading["sha256"] == hashlib.sha256(WRAPPED[:start]).hexdigest()
    assert trailing["where"] == "trailing" and trailing["offset"] == end
    assert trailing["length"] == len(WRAPPED) - end


def test_clean_pdf_needs_no_repair():
    assert preflight.plan_repair(CLEAN) is None


def test_trailing_whitespace_only_is_clean():
    assert preflight.plan_repair(CLEAN + b"\r\n\n") is None


@pytest.mark.parametrize("data", [
    b"\xef\xbb\xbfjunk" + CLEAN,                                   # unknown leading bytes
    CLEAN.rstrip(b"\n") + b"\nstartxref\n999\n%%EOX appended",     # content after the last %%EOF
    WRAPPED.replace(b"--BOUND--", b"--OTHER--"),                   # closing boundary does not match
    CLEAN.rstrip(b"\n") + b"\r\n--BOUND--\r\n",                     # closing boundary with no opening
])
def test_unrecognized_bytes_stop_instead_of_cutting(data):
    with pytest.raises(preflight.PreflightError, match="offset .* length .* preview"):
        preflight.plan_repair(data)
