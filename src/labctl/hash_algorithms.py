"""The hashes ``sdwire hash`` and MCP ``sdwire_hash`` offer.

On its own, outside ``labctl.sdwire`` (whose ``__init__`` imports the
controller), because the CLI needs the names when it is imported.
"""

# hashlib names, plus crc32 (zlib), which is what many boot loaders and
# firmware tools print.
HASH_ALGORITHMS = ("sha256", "sha1", "sha512", "md5", "crc32")
