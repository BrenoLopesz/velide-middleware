# Farmax delivery destination

For a new order or an explicit reread, use the nonblank, trimmed
`ENTREGAS.ENDERECO` from the one verified local delivery. If the column is
absent, NULL or whitespace, use `VENDAS.TEMPENDERECO`. The neighbourhood is
`ENTREGAS.BAIRRO`; the reference remains `VENDAS.TEMPREFERENCIA`. A missing
street in both sources, duplicate deliveries or conflicting item fields require
review. An edit from `Rua A, 1` to `Rua A, 10` on the delivery alone must win
even when both addresses would geocode.

`Order.address` is the destination. `source_context.address` still describes
the sale items: it must remain comparable with pre-upgrade receipts, locked
write checks and cancellation evidence even when `ENTREGAS` has been deleted.
Reopening the application or editing the delivery does not replace a stored
request or queue another import. For an already accepted delivery, check the
owning connection and correct the destination in Velide.

For a linked projection the journal verifies the receipt and the exact delivery
mapping. A difference in the sale address or clocks between items requires
the same branch, sale, customer, sale and delivery dates, and exact original
and current product/position keys. A retained creation event must still match.
Without a retained event the original clock must be present and contradictory
creation/removal evidence blocks the projection. Conflicting item addresses
or references still prevent the write. No single clock is chosen for a split
sale. Intake and cancellation keep their stricter rules.

Compare the effective street with `currentAddress.street` and `houseNumber`
from the linked native state where available. Older APIs and unstructured
results use the retained street. Only street and number from `currentAddress`
are kept. Ignore case, accents, spacing, punctuation and common street-type
abbreviations; geocoder locality suffixes may differ. Compare reference and
known neighbourhood with their intake values. This text comparison is advisory.
A different destination opens **Destino diferente** on the owning
connection. The notice keeps a fingerprint so that
repeated checks do not reopen a reviewed discrepancy. A comparable match
archives it. A later difference reopens it. The integration never copies a
destination between systems.

To check a specific PDV build in a disposable installation, create one pending
delivery, note both street fields, edit the number through the delivery form
and compare the fields again after saving. Verify the preview before submission.
The rule above works whether or not the PDV propagates the edit to the items.
