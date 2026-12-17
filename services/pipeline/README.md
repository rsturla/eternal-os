# Pipeline queue

This is the first part of the [replacement pipeline](../../docs/pipeline/README.md).
It runs locally. The production queue remains unchanged.

## Try it

Use Node 26 in this directory.

```sh
npm ci
npm run check
npm test
npm run bundle
```

The tests start workerd with local SQLite and R2 storage. They generate two
temporary key pairs. The HTTP test adapter exists only in the test bundle.
The bundle command does a dry run.

## State transitions

One Durable Object stores the confirmed base, two ordered validation slots,
a version and a pending push ID in one record. Each mutation reads and writes
that record synchronously. After external work, read it again before saving.

1. The writer initializes the branch from a trusted Git tip. The coordinator
   reads the queue version and proposes a batch on the last proposed tip.
   Only the writer allocates attempt IDs.
2. Either slot can receive signed evidence first. Two distinct ES256 keys
   must attest to the same proposal, attempt, policy and snapshot digests.
   Set the audience to the environment, repository and branch scope.
3. Only the first slot can prepare a push. Recheck evidence and save both
   immutable copies before recording the pending push. A staged record alone
   does not prove that Git accepted the commit.
4. Confirm the exact observed tip before freeing the slot. On uncertainty,
   stop. Invalidation removes a failed batch and all its successors together.

## Before deployment

The private service binding exposes status, proposal and evidence submission.
Tests drive the writer-only operations directly. There is no GitHub adapter,
live approval lookup, push, signing service, build dispatch or publisher yet.
The two local buckets simulate replicas. Production needs independent storage.

Implement trusted initialization, live checks, conditional Git updates and
recovery of rejected pushes before enabling the writer. A new attempt after
a staged record needs a unique proposed tip. Never overwrite a previous
record. Supply SCOPE, POLICY and the two public keys through trusted
configuration. Keep the branch protected during all testing.
