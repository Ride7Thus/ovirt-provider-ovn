# Standalone ovirt-provider-ovn image (linux/amd64) on AlmaLinux 9, where the
# provider runs on Python 3.12 as its el9 RPM does. The image workflow
# (.github/workflows/image.yml) publishes it as
# ghcr.io/<owner>/ovirt-provider-ovn:<release tag>, :latest and :master.
#
# Build:  docker build -t ovirt-provider-ovn .
# Run:    docker run -d -p 9696:9696 -p 35357:35357 -p 9876:9876 \
#             -v /path/to/conf.d:/etc/ovirt-provider-ovn/conf.d:ro \
#             ovirt-provider-ovn
#
# Configuration goes to /etc/ovirt-provider-ovn/conf.d/*.conf, at least
# [OVN REMOTE] ovn-remote pointing at the OVN north database. Logs are
# written to the container's stdout.
#
# The first stage builds the python3.12 dependency RPMs with
# packaging/python3.12/build.sh, the same ones the releases attach for el9.
ARG BASE_IMAGE=quay.io/almalinuxorg/almalinux:9

FROM ${BASE_IMAGE} AS python312-deps
COPY packaging/python3.12 /src/packaging/python3.12
RUN /src/packaging/python3.12/build.sh /python312-deps \
    && \
    dnf clean all

FROM ${BASE_IMAGE}
LABEL org.opencontainers.image.title="ovirt-provider-ovn" \
      org.opencontainers.image.description="oVirt external network provider for OVN: Neutron, Keystone and Octavia APIs on the OVN northbound database" \
      org.opencontainers.image.licenses="GPL-2.0-or-later"

RUN --mount=type=bind,from=python312-deps,source=/python312-deps,target=/python312-deps \
    dnf install -y \
        --repofrompath=python312-deps,/python312-deps \
        --setopt=python312-deps.gpgcheck=0 \
        findutils \
        git \
        make \
        python3.12 \
        python3.12-netaddr \
        python3.12-ovs \
        python3.12-ovsdbapp \
        python3.12-requests \
    && \
    dnf clean all

COPY . /build
RUN cd /build \
    && \
    make PYTHON=python3.12 version.py install \
    && \
    rm -rf /build \
    && \
    useradd --system --no-create-home --shell /sbin/nologin ovirt-provider-ovn \
    && \
    ln -sf /dev/stdout /var/log/ovirt-provider-ovn.log

USER ovirt-provider-ovn
WORKDIR /usr/share/ovirt-provider-ovn

EXPOSE 9696/tcp 35357/tcp 9876/tcp

# Protocol agnostic, works with both http and https.
HEALTHCHECK --interval=30s --timeout=3s \
    CMD python3.12 -c "import socket; socket.create_connection(('127.0.0.1', 9696), 2)"

ENTRYPOINT ["python3.12", "/usr/share/ovirt-provider-ovn/ovirt_provider_ovn.py"]
