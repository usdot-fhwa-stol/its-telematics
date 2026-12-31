import hashlib
import json
import os
import pickle
from pathlib import Path

import asn1tools
import pytest

from v2x_analytics.codec import MSG_ID_TO_TYPE, J2735Codec, J2735DecodeError
from v2x_analytics.codec.spec import build

# The J2735 ASN.1 can't be in the repo, so the codec is tested on a stand-in with the same
# MessageFrame shape. The tests marked `real` also run when V2X_J2735_SPEC names a built spec.
FAKE_ASN = Path(__file__).parent / "data" / "codec" / "fake_j2735.asn"
REAL_PSM = Path(__file__).parent / "data" / "codec" / "psm.hex"
# a TestMessage00 as asn1tools takes it, and as the codec returns it
FAKE_MESSAGE = {"count": 5, "flags": (b"\xa0", 8), "id": bytes.fromhex("00ff10ab"), "codes": [513, 12, 7],
                "pos": ("xy", {"x": -3, "y": 40})}
FAKE_MESSAGE_DECODED = {"count": 5, "flags": [0b10100000, 8], "id": "00ff10ab", "codes": [513, 12, 7],
                        "pos": ["xy", {"x": -3, "y": 40}]}
REAL_SPEC = os.environ.get("V2X_J2735_SPEC", "")
real = pytest.mark.skipif(not os.path.exists(REAL_SPEC), reason="V2X_J2735_SPEC not set")


def frame_hex(spec, message: dict, message_id: int = 240, type_name: str = "TestMessage00") -> str:
    """A MessageFrame around a message (a TestMessage00 unless said), encoded by asn1tools itself."""
    frame = {"messageId": message_id, "value": spec.encode(type_name, message)}
    return spec.encode("MessageFrame", frame).hex()


@pytest.fixture(scope="module")
def spec_path(tmp_path_factory):
    path = tmp_path_factory.mktemp("spec") / "fake.pkl"
    assert build(FAKE_ASN.parent, path, "test")["asn1tools"] == asn1tools.__version__
    return str(path)


@pytest.fixture(scope="module")
def codec(spec_path):
    return J2735Codec(spec_path)


def test_frame_is_decoded_to_plain_data(codec):
    encoded = frame_hex(codec.spec, FAKE_MESSAGE)
    frame = {"messageId": 240, "value": ["TestMessage00", FAKE_MESSAGE_DECODED]}
    assert codec.info["edition"] == "test"
    assert codec.decode(encoded) == frame
    assert codec.decode(encoded.upper()) == frame
    assert codec.decode(bytes.fromhex(encoded)) == frame
    json.dumps(frame)


def test_types_come_from_the_schema_not_the_value(codec):
    # two integers look like a BIT STRING [value, bits]; hex-looking text looks like an OCTET STRING
    message = {**FAKE_MESSAGE, "codes": [513, 12], "name": "cafe1234"}
    decoded = codec.decode(frame_hex(codec.spec, message))["value"][1]
    assert decoded["codes"] == [513, 12]
    assert decoded["name"] == "cafe1234"


def test_unknown_message_id_is_kept_as_hex(codec):
    body = codec.spec.encode("TestMessage00", FAKE_MESSAGE).hex()
    assert codec.decode(frame_hex(codec.spec, FAKE_MESSAGE, message_id=999)) == {"messageId": 999, "value": body}


def test_bsm_part_ii_is_decoded_by_its_id(codec):
    extensions = codec.spec.encode("VehicleSafetyExtensions", {"events": (b"\x80\x08", 13)})
    message = {"partII": [{"partII-Id": 0, "partII-Value": extensions}, {"partII-Id": 9, "partII-Value": extensions}]}
    decoded = codec.decode(frame_hex(codec.spec, message, 20, "BasicSafetyMessage"))["value"][1]
    assert decoded["partII"] == [
        {"partII-Id": 0, "partII-Value": ["VehicleSafetyExtensions", {"events": [0b1000000000001, 13]}]},
        {"partII-Id": 9, "partII-Value": extensions.hex()}]                  # unlisted id: kept as hex


def test_part_ii_of_a_ccm_is_decoded_by_the_ccm_table(codec):
    # id 1 is another type in a BSM, under the same member names
    message = {"partII": [{"partII-Id": 1, "partII-Value": codec.spec.encode("LightVehicleCCMExtensions", {"axles": 5})}]}
    decoded = codec.decode(frame_hex(codec.spec, message, 40, "CooperativeControlMessage"))["value"][1]
    assert decoded["partII"] == [{"partII-Id": 1, "partII-Value": ["LightVehicleCCMExtensions", {"axles": 5}]}]


def test_extension_group_and_nested_message_are_converted(codec):
    message = {**FAKE_MESSAGE, "groupId": b"\xab\xcd", "child": FAKE_MESSAGE}
    decoded = codec.decode(frame_hex(codec.spec, message))["value"][1]
    assert decoded["groupId"] == "abcd"
    assert decoded["child"] == FAKE_MESSAGE_DECODED


def test_choice_alternative_from_a_newer_edition(codec):
    newer_asn = FAKE_ASN.read_text().replace("unknown NULL, ...", "unknown NULL, ..., heading INTEGER (0..359)")
    newer_spec = asn1tools.compile_string(newer_asn, "uper")
    decoded = codec.decode(frame_hex(newer_spec, {**FAKE_MESSAGE, "pos": ("heading", 90)}))["value"][1]
    assert decoded == {**FAKE_MESSAGE_DECODED, "pos": [None, None]}


@pytest.mark.parametrize("data", ["", "0", "zz", "00f0", b"\x00"])
def test_undecodable_data_raises_one_error_type(codec, data):
    with pytest.raises(J2735DecodeError):
        codec.decode(data)


def test_cut_short_frame_raises_the_decode_error(codec):
    cut_short = frame_hex(codec.spec, FAKE_MESSAGE)[:-8]
    with pytest.raises(J2735DecodeError):
        codec.decode(cut_short)


def test_value_outside_its_range_is_refused(codec):
    # x is INTEGER (-100..100), sent in 8 bits: asn1tools encodes 120 when its own check is off
    out_of_range = {**FAKE_MESSAGE, "pos": ("xy", {"x": 120, "y": 40})}
    frame = {"messageId": 240, "value": codec.spec.encode("TestMessage00", out_of_range, check_constraints=False)}
    encoded_frame = codec.spec.encode("MessageFrame", frame)
    with pytest.raises(J2735DecodeError, match="pos.xy.x: Expected an integer between -100 and 100, but got 120"):
        codec.decode(encoded_frame)


def test_data_of_another_type_is_refused(codec):
    with pytest.raises(TypeError):
        codec.decode(5)                             # bytes(5) would be five zero bytes


def test_spec_built_with_another_asn1tools_is_refused(spec_path, monkeypatch):
    monkeypatch.setattr(asn1tools, "__version__", "0.0.1")
    with pytest.raises(RuntimeError, match="built with asn1tools"):
        J2735Codec(spec_path)


@pytest.mark.parametrize("content", [b"", b"not a spec\n", pickle.dumps({"asn1tools": asn1tools.__version__})])
def test_file_that_is_not_a_spec_is_refused_before_unpickling(tmp_path, content):
    path = tmp_path / "other.pkl"
    path.write_bytes(content)
    with pytest.raises(RuntimeError, match="not a J2735 spec file"):
        J2735Codec(str(path))


def test_missing_spec_file_says_how_to_build_it(tmp_path):
    with pytest.raises(RuntimeError, match="python -m v2x_analytics.codec"):
        J2735Codec(str(tmp_path / "missing.pkl"))


def test_spec_file_must_match_the_expected_sha256(spec_path, monkeypatch):
    monkeypatch.setenv("V2X_J2735_SPEC_SHA256", "0" * 64)
    with pytest.raises(RuntimeError, match="V2X_J2735_SPEC_SHA256"):
        J2735Codec(spec_path)
    monkeypatch.setenv("V2X_J2735_SPEC_SHA256", hashlib.sha256(Path(spec_path).read_bytes()).hexdigest())
    assert J2735Codec(spec_path).info["edition"] == "test"


def test_sources_that_use_relative_oid_without_defining_it_are_built(tmp_path):
    asn = FAKE_ASN.read_text().rsplit("\nEND", 1)[0] + "\nAuthority ::= RELATIVE-OID\nEND\n"
    (tmp_path / "fake.asn").write_text(asn)
    build(tmp_path, tmp_path / "fake.pkl", "test")          # asn1tools alone has no RELATIVE-OID
    spec = J2735Codec(str(tmp_path / "fake.pkl")).spec
    assert spec.decode("Authority", spec.encode("Authority", b"\x81\x01")) == b"\x81\x01"


@real
def test_real_spec_decodes_a_psm():
    frame = J2735Codec().decode(REAL_PSM.read_text().strip())
    assert frame["messageId"] == 32
    assert frame["value"][0] == "PersonalSafetyMessage"
    assert frame["value"][1]["basicType"] == "aPEDESTRIAN"


@real
def test_real_spec_has_every_listed_message_type():
    assert not [name for name in MSG_ID_TO_TYPE.values() if name not in J2735Codec().spec.types]
