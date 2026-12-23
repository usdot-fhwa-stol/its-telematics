"""J2735 codec: decodes MessageFrames from UPER.

    codec = J2735Codec()                  # spec file from V2X_J2735_SPEC (see spec.py)
    frame = codec.decode("0014...")       # {"messageId": 20, "value": ["BasicSafetyMessage", {...}]}

The decoded form is plain Python data (see convert.py): SEQUENCE = dict, SEQUENCE OF = list,
CHOICE and open types = [name, value], BIT STRING = [integer, bits], OCTET STRING = hex.

Decoding is CPU-bound pure Python: to use more than one core, run one codec per worker process.
"""

from __future__ import annotations

from binascii import unhexlify

from .convert import DecodedValueConverter
from .spec import load


class J2735DecodeError(ValueError):
    """The data is not a message of the type: not hex, cut short, corrupt, or with a value
    outside the range the standard allows."""


class J2735Codec:
    def __init__(self, spec_path: str | None = None):
        self.spec, self.info = load(spec_path)
        self._converter = DecodedValueConverter(self.spec)

    def decode(self, data: str | bytes) -> dict:
        """A MessageFrame, as hex (str) or as the bytes themselves."""
        return self.decode_message("MessageFrame", data)

    def decode_message(self, type_name: str, data: str | bytes) -> dict:
        """A bare message, without the MessageFrame around it. Bytes after the message are ignored."""
        if not isinstance(data, (str, bytes, bytearray, memoryview)):
            raise TypeError(f"expected hex (str) or bytes, got {type(data).__name__}")
        compiled_type = self.spec.types[type_name]
        try:
            encoded = unhexlify(data) if isinstance(data, str) else bytes(data)
            decoded = compiled_type.decode(encoded)
            # UPER can carry a number outside its range (0..100 is sent in 7 bits, which reach 127):
            # asn1tools only refuses it when asked to
            compiled_type.check_constraints(decoded)
            return self._converter.to_plain(compiled_type.type, decoded, type_name)
        # asn1tools raises its own errors and, on corrupt data, IndexError, ValueError and
        # NotImplementedError: one type lets a caller skip the message and carry on
        except Exception as error:
            raise J2735DecodeError(f"not a decodable {type_name}: {error}") from error
