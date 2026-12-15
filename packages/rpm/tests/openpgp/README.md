The [signed test RPM](https://github.com/rpm-software-management/rpm/blob/f832c7e69945248dd5bcfcacfd10c176ee300fa2/tests/data/RPMS/hello-2.0-1.x86_64-signed.rpm)
comes unchanged from RPM 6.1.0 under the upstream COPYING terms.
Its SHA256 digest is `d32735351a8952afc9e4afd7309e3a1929288eff5af32526934314f1f304ff7f`.

Both architectures inspect the same bytes without installing or executing them.
With Sequoia disabled, RPM must report unsupported OpenPGP verification even
when the header and payload digests match.
