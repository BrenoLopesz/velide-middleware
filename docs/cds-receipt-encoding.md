# CDS receipt encoding

`cds_receipt_encoding` is an installation setting alongside `folder_to_watch`.
Its default is `windows-1252`. For a **new, unbound installation** whose
CDS order exports have been verified as DOS Portuguese text compatible
with CP850, set `cds_receipt_encoding: cp850` before first observation.
The setting applies to the whole source folder and all backend profiles.

Verify against known accented text in original files. Some bytes are
valid in both encodings with different meanings. For example, byte
`0x80` gives `Ç` in CP850 and `€` in Windows-1252. A successful decode
cannot choose the encoding. ASCII alone is inconclusive. Mixed-encoding
folders require review.

The baseline, listener, upgrade inventory and inventory export use the
configured encoding. Receipt identifiers still use the original filename
and timestamp. Existing Windows-1252 source bindings stay unchanged.
The CP850 option has a distinct source binding to prevent silent
reinterpretation of previously accepted receipts. Switching a bound
installation requires a separately reviewed migration; changing this
setting alone can block startup. Keep the original inventory, baseline,
database and ownership records. Never delete them to bypass a mismatch.
Previously unreadable files and changed receipts still require review.
