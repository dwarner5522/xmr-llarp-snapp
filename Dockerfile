# The xmr-llarp-snapp .deb: the patched llarpd and the miner, built from the pinned commits
# of xmr-llarp-snode and xmr-llarp-client, plus this repository's Python code.
#   docker buildx build --build-arg VERSION=0.1.0 --target out --output type=local,dest=dist .
ARG BASE=ubuntu:22.04

FROM ${BASE} AS build
ARG DEBIAN_FRONTEND=noninteractive
RUN apt-get update -q \
 && apt-get install -y -q --no-install-recommends \
      build-essential g++-12 cmake ninja-build git pkg-config ca-certificates file patchelf \
      libuv1-dev libsodium-dev libjemalloc-dev libssl-dev libgeoip-dev \
 && rm -rf /var/lib/apt/lists/*
ENV CC=gcc-12 CXX=g++-12
WORKDIR /src

# llarpd: the same source, patches and options as xmr-llarp-snode/vps/Dockerfile
ARG LLARP_REPO=https://github.com/majestrate/llarp.git
ARG LLARP_COMMIT=9540db2e76d2ff358c10c3e1da4a419d90122d92
ARG SNODE_REPO=https://github.com/dwarner5522/xmr-llarp-snode.git
ARG SNODE_COMMIT=8407ccfa20ec9c665eed9ddd5dccacafc4db8090
RUN git clone -q "$SNODE_REPO" snode && git -C snode checkout -q "$SNODE_COMMIT" \
 && git clone -q "$LLARP_REPO" llarp && git -C llarp checkout -q "$LLARP_COMMIT" \
 && git -C llarp submodule update -q --init --recursive \
 && for p in snode/llarpd/patches/*.patch; do git -C llarp apply "/src/$p" || exit 1; done \
 && cmake -S llarp -B build -G Ninja \
      -DCMAKE_BUILD_TYPE=Release -DNATIVE_BUILD=OFF -DWITH_SETCAP=OFF -DWITH_SYSTEMD=OFF \
      -DWITH_TESTS=OFF -DBUILD_SHARED_LIBS=OFF \
      -DLLARP_VERSIONTAG="$(echo "$LLARP_COMMIT" | cut -c1-9)-xmrledger" \
 && ninja -C build llarpd && install -D -m 755 build/daemon/llarpd /bins/llarpd \
 && strip /bins/llarpd && /bins/llarpd --version

# the miner, for any CPU of this architecture
ARG CLIENT_REPO=https://github.com/dwarner5522/xmr-llarp-client.git
ARG CLIENT_COMMIT=4e81dcbb7340802c567d30a184cf07bbc955d866
RUN git clone -q "$CLIENT_REPO" client && git -C client checkout -q "$CLIENT_COMMIT" \
 && ARCH=default SKIP_LLARPD=1 OUT_DIR=/bins client/build.sh && strip /bins/xmr-llarp-miner

FROM build AS deb
ARG TARGETARCH
ARG VERSION=0.0.0
COPY . /src/snapp
# xmrclient/ must be the pinned client's
RUN diff -r /src/client/xmrclient /src/snapp/xmrclient \
 && /src/snapp/build-deb.sh /bins "$VERSION" "$TARGETARCH" /dist && dpkg-deb -I /dist/*.deb

FROM scratch AS out
COPY --from=deb /dist/ /
