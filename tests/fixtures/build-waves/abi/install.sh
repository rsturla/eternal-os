#!/bin/sh
# Run inside a fresh, offline builder container.
set -eu
dnf5 -y --installroot=/clean --releasever=rolling --no-gpgchecks \
    --setopt=install_weak_deps=False --repofrompath=tools,file:///tools \
    --repofrompath=candidate,file:///candidate --repo=tools --repo=candidate \
    install abi-app abi-unrelated
dnf5 --installroot=/clean --releasever=rolling check
# A compatible export does not change the client's output. Check installed
# versions and file digests against the RPMs in the sealed repository.
identity='%{NAME} %{EPOCHNUM}:%{VERSION}-%{RELEASE}.%{ARCH} [%{FILEDIGESTS} ]'
for file in /candidate/*.rpm; do
    name=$(rpm -qp --qf '%{NAME}' "$file")
    case "$name" in
        abi-a|abi-b|abi-app|abi-unrelated)
            expected=$(rpm -qp --qf "$identity" "$file")
            installed=$(rpm --root /clean -q --qf "$identity" "$name")
            if [ "$installed" != "$expected" ]; then
                echo "Installed $name differs from the sealed candidate" >&2
                exit 1
            fi
            ;;
    esac
done
rpm --root /clean -qa --qf '%{NAME}\n' > /clean.names
while read -r name; do
    case "$name" in
        *-devel|gcc|gcc-[0-9]*|binutils|diffutils)
            echo "Build or test dependency in the runtime root: $name" >&2
            exit 1
            ;;
    esac
done < /clean.names
for library in a b; do
    path="/clean/usr/lib64/libfixture-$library.so"
    test -f "$path.$2"
    if [ "$2" = 2 ] && { [ -e "$path.1" ] || [ -L "$path.1" ]; }; then
        echo "Obsolete library in the runtime root: $path.1" >&2
        exit 1
    fi
done
actual=$(LD_BIND_NOW=1 chroot /clean /usr/bin/abi-app)
test "$actual" = "$1"
rpm --root /clean -qa --qf '%{NAME}-%{VERSION}-%{RELEASE}.%{ARCH}\n' > /clean.packages
sort /clean.packages
