#!/bin/bash
# Run only from a trusted, administrator-controlled checkout.
set -euo pipefail
[[ $EUID == 0 && $# == 0 ]] || exit 1
export PATH=/usr/bin:/bin
umask 022
node=/opt/node24
sdk=/opt/deepseek-harness
[[ ! -e $sdk && ! -L $sdk ]] || { echo 'SDK already present. Verify before upgrading.' >&2; exit 1; }
scratch=$(mktemp -d)
trap 'rm -rf -- "$scratch"' EXIT
if [[ ! -e $node && ! -L $node ]]; then
    curl -fsSL --retry 3 https://nodejs.org/dist/v24.22.1/node-v24.22.1-linux-x64.tar.xz -o "$scratch/node.tar.xz"
    echo "6c172a9ab6718f7b801fb5a7bd486af2ee5e32758086a04b84fcce2aa77095e6  $scratch/node.tar.xz" | sha256sum -c -
    mkdir "$node"
    tar -xJf "$scratch/node.tar.xz" --no-same-owner --strip-components=1 -C "$node"
fi
[[ $(stat -c %u "$node/bin/node") == 0 && $("$node/bin/node" -v) == v24.22.1 ]] || exit 1
mkdir "$scratch/runtime"
cp Linux/dsh/package*.json "$scratch/runtime/"
export PATH=$node/bin:$PATH
npm ci --prefix "$scratch/runtime" --ignore-scripts --no-audit --no-fund
mkdir "$scratch/runtime/bin"
printf '%s\n' '#!/bin/sh' 'exec /opt/node24/bin/node /opt/deepseek-harness/node_modules/@deepseek-ai/dsh/lib/bin.js "$@"' > "$scratch/runtime/bin/dsh"
chmod 755 "$scratch/runtime/bin/dsh"
mv "$scratch/runtime" "$sdk"
bash Linux/sandbox.sh
