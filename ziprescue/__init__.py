"""ZIP32 photo recovery toolkit for the mountaintop observatory link.

The station's downlink drops at most one 256-byte block per round.  Photos
are stored (uncompressed, unencrypted) in a single-volume ZIP32 archive and
the local file headers carry the original length and CRC-32.  Bytes that
were missed on the link arrive zero-filled; this package parses such an
archive, works out which photos can be restored from their CRC alone, plans
a minimal set of retransmission blocks, and validates blocks submitted one
at a time.
"""

__version__ = "1.0.0"
