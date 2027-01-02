#!/bin/bash -ex

CONTAINER_CMD=${CONTAINER_CMD:=podman}

EXEC_PATH=$(dirname "$(realpath "$0")")
PROJECT_ROOT=$(git rev-parse --show-toplevel)
EXPORTED_ARTIFACTS_DIR="${EXPORT_DIR:=exported-artifacts}"

IMAGE_TAG="${IMAGE_TAG:=almalinux-9}"
OVN_CONTROLLER_IMG="${CONTROLLER_IMG:=ovirt/ovn-controller}"
OVIRT_PROVIDER_OVN_IMG="${PROVIDER_IMG:=ovirt/ovirt-provider-ovn}"

PROVIDER_PATH="$PROJECT_ROOT"/provider
CONTAINER_SRC_CODE_PATH="/ovirt-provider-ovn"

AUTOMATED_TEST_TARGET="${TEST_TARGET:-integration-tests}"

test -t 1 && USE_TTY="t"

function container_ip {
  ${CONTAINER_CMD} inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' $1
}

function container_exec {
  ${CONTAINER_CMD} exec "-i$USE_TTY" "$1" /bin/bash -c "$2"
}

function load_kernel_modules {
  if [ -n "$SKIP_KERNEL_MODULES" ]; then
    return
  fi
  modprobe openvswitch
}

function enable_ipv6 {
  container_exec "$1" "echo 0 > /proc/sys/net/ipv6/conf/all/disable_ipv6"
}

function destroy_env {
  mkdir -p "$EXPORTED_ARTIFACTS_DIR"
  collect_sys_info
  collect_ovn_data
  collect_provider_logs
  collect_journalctl_data
  chmod -R a+rw "$EXPORTED_ARTIFACTS_DIR"
  if [ -n "$OVN_CONTROLLER_ID" ]; then
     ${CONTAINER_CMD} rm -f "$OVN_CONTROLLER_ID"
  fi
  if [ -n "$PROVIDER_ID" ]; then
     ${CONTAINER_CMD} rm -f "$PROVIDER_ID"
  fi
}

function start_provider_container {
  kernel_version="$(uname -r)"
  modules_mount=""
  if [ -d "/lib/modules/$kernel_version" ]; then
    modules_mount="-v /lib/modules/$kernel_version:/lib/modules/$kernel_version:ro"
  fi
  PROVIDER_ID="$(
    ${CONTAINER_CMD} run --privileged -d \
	  -v $PROJECT_ROOT/:$CONTAINER_SRC_CODE_PATH \
	  $modules_mount \
	  -p 9696:9696 -p 35357:35357 -p 9876:9876 \
    $OVIRT_PROVIDER_OVN_IMG:$IMAGE_TAG
  )"
  enable_ipv6 "$PROVIDER_ID"
  PROVIDER_IP="$(container_ip $PROVIDER_ID)"
  create_rpms
  install_provider_on_container
  activate_provider_traces
  start_provider_container_services
}

function start_controller_container {
  OVN_CONTROLLER_ID="$(${CONTAINER_CMD} run --privileged -d $OVN_CONTROLLER_IMG:$IMAGE_TAG)"
  enable_ipv6 "$OVN_CONTROLLER_ID"
  OVN_CONTROLLER_IP="$(container_ip $OVN_CONTROLLER_ID)"
  container_exec "$OVN_CONTROLLER_ID" "OVN_SB_IP=$PROVIDER_IP ./boot-controller.sh"
}

function configure_gateway_chassis {
  # Bind router gateways to the test controller, needed for SNAT and
  # floating IPs.
  OVN_GATEWAY_CHASSIS="$(
    container_exec "$OVN_CONTROLLER_ID" \
      "ovs-vsctl get Open_vSwitch . external_ids:system-id" | tr -d '"\r'
  )"
  container_exec "$PROVIDER_ID" "
    printf '[NETWORK]\novn-gateway-chassis=%s\n' $OVN_GATEWAY_CHASSIS \
      > /etc/ovirt-provider-ovn/conf.d/20-gateway-chassis.conf && \
    printf '[NETWORK]\novn-dns-enabled=true\n' \
      > /etc/ovirt-provider-ovn/conf.d/30-dns.conf && \
    systemctl restart ovirt-provider-ovn
  "
  wait_for_provider
  export OVN_GATEWAY_CHASSIS
}

function wait_for_provider {
  container_exec "$PROVIDER_ID" "
    for i in \$(seq 60); do
      python3 -c 'import socket; socket.create_connection((\"127.0.0.1\", 9696), 1)' \
        2>/dev/null && exit 0
      sleep 1
    done
    exit 1
  "
}

# On el8/el9 the provider runs on python3.12, with the packages built by
# packaging/python3.12/build.sh. CI downloads them to exported-deps/el<N>.
function install_python312_deps {
  container_exec "$PROVIDER_ID" "
    . /etc/os-release
    el=\${VERSION_ID%%.*}
    [[ \$el == 8 || \$el == 9 ]] || exit 0
    deps=$CONTAINER_SRC_CODE_PATH/exported-deps/el\$el
    if [[ ! -d \$deps ]]; then
      echo \"el\$el needs the python3.12 deps in \$deps\" >&2
      exit 1
    fi
    dnf install -y \
      --repofrompath=python312-deps,\$deps \
      --setopt=python312-deps.gpgcheck=0 \
      python3.12 \
      python3.12-netaddr \
      python3.12-ovs \
      python3.12-ovsdbapp \
      python3.12-requests
  "
}

function create_rpms {
  cleanup_past_builds
  install_python312_deps
  container_exec "$PROVIDER_ID" "touch /var/log/ovirt-provider-ovn.log"
  # Fix git ownership issue in container
  container_exec "$PROVIDER_ID" "git config --global --add safe.directory $CONTAINER_SRC_CODE_PATH"
  container_exec "$PROVIDER_ID" "
    cd $CONTAINER_SRC_CODE_PATH && \
    make rpm
  "
}

function cleanup_past_builds {
  rm -f "$PROJECT_ROOT"/ovirt-provider-ovn-*.tar.gz
}

function install_provider_on_container {
  container_exec "$PROVIDER_ID" "dnf install -y --disablerepo=* $CONTAINER_SRC_CODE_PATH/tmp.repos/RPMS/noarch/ovirt-provider-ovn-1.*.rpm"
}

function start_provider_container_services {
  container_exec "$PROVIDER_ID" "./boot-northd.sh && systemctl start ovirt-provider-ovn"
}

function activate_provider_traces {
  container_exec "$PROVIDER_ID" "sed -i_backup s/INFO/DEBUG/g /etc/ovirt-provider-ovn/logger.conf"
}

function collect_ovn_data {
  echo "Collecting data from OVN containers ..."
  if [ -n "$PROVIDER_ID" ]; then
    ${CONTAINER_CMD} cp "$PROVIDER_ID":/var/lib/ovn/ovnnb_db.db "$EXPORTED_ARTIFACTS_DIR"
    ${CONTAINER_CMD} cp "$PROVIDER_ID":/var/lib/ovn/ovnsb_db.db "$EXPORTED_ARTIFACTS_DIR"
    ${CONTAINER_CMD} cp "$PROVIDER_ID":/var/log/ovn/ovn-northd.log "$EXPORTED_ARTIFACTS_DIR"
  fi
  if [ -n "$OVN_CONTROLLER_ID" ]; then
    ${CONTAINER_CMD} cp "$OVN_CONTROLLER_ID":/var/log/ovn/ovn-controller.log "$EXPORTED_ARTIFACTS_DIR"
  fi
}

function collect_provider_logs {
  if [ -n "$PROVIDER_ID" ]; then
    ${CONTAINER_CMD} cp "$PROVIDER_ID":/var/log/ovirt-provider-ovn.log "$EXPORTED_ARTIFACTS_DIR"
  fi
}

function collect_sys_info {
    cp /etc/os-release $EXPORTED_ARTIFACTS_DIR || true
    uname -a > $EXPORTED_ARTIFACTS_DIR/kernel_info.txt
}

function collect_journalctl_data {
  if [ -n "$PROVIDER_ID" ]; then
    container_exec "$PROVIDER_ID" "journalctl -xe > /var/log/journalctl.log"
    ${CONTAINER_CMD} cp "$PROVIDER_ID":/var/log/journalctl.log "$EXPORTED_ARTIFACTS_DIR"
  fi
}

trap destroy_env EXIT
load_kernel_modules
start_provider_container
start_controller_container
configure_gateway_chassis
if [ -n "$RUN_INTEG_TESTS" ]; then
  export PROVIDER_CONTAINER_ID=$PROVIDER_ID
  export CONTROLLER_CONTAINER_ID=$OVN_CONTROLLER_ID
  export CONTAINER_PLATFORM=$CONTAINER_CMD
  tox -e "$AUTOMATED_TEST_TARGET"
  destroy_env
fi
trap - EXIT
cleanup_past_builds
