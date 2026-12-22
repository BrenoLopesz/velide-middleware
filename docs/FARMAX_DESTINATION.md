# Farmax delivery destination

For a new order or an explicit reread, use the nonblank, trimmed
`ENTREGAS.ENDERECO` from the one verified local delivery. If the column is
absent, NULL or whitespace, use `VENDAS.TEMPENDERECO`. The neighbourhood is
`ENTREGAS.BAIRRO`; the reference remains `VENDAS.TEMPREFERENCIA`. A missing
street in both sources, duplicate deliveries or conflicting item fields require
review. An edit from `Rua A, 1` to `Rua A, 10` on the delivery alone changes
the header-derived destination. The [dispatch guard](FARMAX_DISPATCH.md)
requires agreement before the first POST and before confirming a correction
for a qualified receipt. A header-only
correction can disagree with the printed slip even if both streets geocode.

`Order.address` is the destination. `source_context.address` still describes
the sale items: it must remain comparable with pre-upgrade receipts, locked
write checks and cancellation evidence even when `ENTREGAS` has been deleted.
Reopening the application or editing the delivery does not replace a stored
request or queue another import. For an already accepted delivery, check the
owning connection and correct the destination in Velide.

To check a specific PDV build in a disposable installation, create one pending
delivery, note both street fields, edit the number through the delivery form
and compare the fields again after saving. Verify the preview before submission.
Check all copies of the street, neighbourhood and reference, including the printout.
