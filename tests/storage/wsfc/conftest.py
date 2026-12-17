"""Shared Windows VMs, Active Directory and failover cluster for the iSCSI scenarios."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from json import dumps
from logging import getLogger
from secrets import token_urlsafe
from typing import TYPE_CHECKING

from ocp_resources.datavolume import DataVolume
from ocp_resources.persistent_volume_claim import PersistentVolumeClaim
from ocp_resources.resource import ResourceEditor
from ocp_resources.storage_class import StorageClass
from ocp_resources.virtual_machine_cluster_preference import VirtualMachineClusterPreference
from pytest import fixture
from pytest_testconfig import config as py_config

from tests.storage.wsfc.constants import (
    ADD_CLUSTER_DISKS_SCRIPT,
    CLUSTER_INTERFACE,
    CLUSTER_NAME,
    CLUSTER_SUBNET,
    CONFIGURE_CLUSTER_NETWORK_SCRIPT,
    CREATE_CLUSTER_SCRIPT,
    CREATE_DOMAIN_SCRIPT,
    DC_IP,
    DC_NAME,
    DOMAIN,
    DOMAIN_CONTROLLER_READY_SCRIPT,
    DOMAIN_MEMBER_READY_SCRIPT,
    DOMAIN_NETBIOS,
    GUEST_IPS,
    JOIN_DOMAIN_SCRIPT,
    MANAGEMENT_NETWORK,
    MASQUERADE_INTERFACE,
    NODE_NAMES,
    PERSISTENT_RESERVATION_CONFIGURATION,
    SHARED_LUNS,
    TRIDENT_CSI_PROVISIONER,
    TRIDENT_ISCSI_STORAGE_CLASS,
    WINDOWS_CPU_CORES,
    WINDOWS_CPU_SOCKETS,
    WINDOWS_MEMORY,
    WINDOWS_ROOT_DISK_BUS,
    WINDOWS_VMS,
)
from tests.storage.wsfc.utils import (
    WindowsVmWithSharedLuns,
    reboot_into_domain,
    shared_windows_lun_ids,
    verify_iscsi_worker_prerequisites,
)
from utilities.constants.cluster import WORKER_NODE_LABEL_KEY
from utilities.constants.images import OS_FLAVOR_WINDOWS
from utilities.constants.networking import FLAT_OVERLAY_STR
from utilities.constants.timeouts import TIMEOUT_10MIN, TIMEOUT_25MIN, TIMEOUT_30MIN
from utilities.constants.virt import ES_NONE
from utilities.hco import wait_for_hco_post_update_stable_state
from utilities.infra import get_node_selector_dict, get_nodes_with_label, unique_name
from utilities.network import get_vmi_mac_address_by_iface_name, network_nad
from utilities.storage import data_volume_template_with_source_ref_dict
from utilities.virt import (
    VirtualMachineForTests,
    assert_vm_not_error_status,
    get_or_create_golden_image_data_source,
    get_windows_os_dict,
    wait_for_running_vm,
    wait_for_windows_vm,
)
from utilities.windows import run_powershell_commands

if TYPE_CHECKING:
    from kubernetes.dynamic import DynamicClient
    from ocp_resources.data_source import DataSource
    from ocp_resources.hyperconverged import HyperConverged
    from ocp_resources.namespace import Namespace
    from ocp_resources.node import Node
    from ocp_resources.pod import Pod

LOGGER = getLogger(name=__name__)


@fixture(scope="class")
def shared_iscsi_workers(schedulable_nodes: list[Node]) -> list[Node]:
    """Select one schedulable worker per Windows VM."""
    workers = get_nodes_with_label(nodes=schedulable_nodes, label=WORKER_NODE_LABEL_KEY)[: len(WINDOWS_VMS)]
    assert len(workers) == len(WINDOWS_VMS), f"The shared LUN test requires {len(WINDOWS_VMS)} schedulable workers"
    return workers


@fixture(scope="class")
def workers_with_iscsi_prerequisites(shared_iscsi_workers: list[Node], workers_utility_pods: list[Pod]) -> list[Node]:
    """Validate iSCSI and multipath configuration on the selected workers."""
    for worker in shared_iscsi_workers:
        verify_iscsi_worker_prerequisites(worker=worker, utility_pods=workers_utility_pods)
    return shared_iscsi_workers


@fixture(scope="class")
def enabled_scsi_persistent_reservations(
    admin_client: DynamicClient,
    hco_namespace: Namespace,
    hyperconverged_resource_scope_class: HyperConverged,
) -> Iterator[None]:
    """Enable SCSI persistent reservations for the test class and restore the HCO afterward."""
    hco = hyperconverged_resource_scope_class
    storage = hco.instance.to_dict()["spec"].get("storage", {})
    if storage.get(PERSISTENT_RESERVATION_CONFIGURATION, {}).get("enabled") is True:
        yield
        return

    patch = {"spec": {"storage": {PERSISTENT_RESERVATION_CONFIGURATION: {"enabled": True}}}}
    try:
        with ResourceEditor(patches={hco: patch}):
            wait_for_hco_post_update_stable_state(admin_client=admin_client, hco_namespace=hco_namespace)
            yield
    finally:
        wait_for_hco_post_update_stable_state(admin_client=admin_client, hco_namespace=hco_namespace)


@fixture(scope="class")
def trident_iscsi_storage_class(admin_client: DynamicClient) -> StorageClass:
    """Find the Trident StorageClass used for disposable shared LUNs."""
    storage_class = StorageClass(name=TRIDENT_ISCSI_STORAGE_CLASS, client=admin_client)
    storage_class_info = storage_class.instance
    assert storage_class_info.provisioner == TRIDENT_CSI_PROVISIONER, (
        f"StorageClass {storage_class.name} must use the Trident CSI provisioner"
    )
    assert storage_class_info.reclaimPolicy == StorageClass.ReclaimPolicy.DELETE, (
        f"StorageClass {storage_class.name} must use reclaimPolicy Delete for disposable LUNs, "
        f"got {storage_class_info.reclaimPolicy}"
    )
    return storage_class


@fixture(scope="class")
def shared_iscsi_luns(
    unprivileged_client: DynamicClient,
    namespace: Namespace,
    trident_iscsi_storage_class: StorageClass,
) -> Iterator[dict[str, str]]:
    """Provision the shared LUNs and yield their PVC names and requested sizes."""
    with ExitStack() as stack:
        lun_sizes = {}
        for name, size in SHARED_LUNS.items():
            claim_name = unique_name(name=name)
            claim = PersistentVolumeClaim(
                name=claim_name,
                namespace=namespace.name,
                client=unprivileged_client,
                storage_class=trident_iscsi_storage_class.name,
                accessmodes=PersistentVolumeClaim.AccessMode.RWX,
                volume_mode=PersistentVolumeClaim.VolumeMode.BLOCK,
                size=size,
            )
            stack.enter_context(cm=claim)
            lun_sizes[claim_name] = size
        yield lun_sizes


@fixture(scope="class")
def windows_boot_storage_class() -> str:
    """Select the configured boot StorageClass separately from the shared iSCSI LUNs."""
    storage_class = py_config["default_storage_class"]
    assert storage_class != TRIDENT_ISCSI_STORAGE_CLASS, (
        f"Use the suite's boot StorageClass as the default; {TRIDENT_ISCSI_STORAGE_CLASS} is for the shared LUNs"
    )
    return storage_class


@fixture(scope="class")
def windows_data_sources(
    admin_client: DynamicClient, golden_images_namespace: Namespace, windows_boot_storage_class: str
) -> Iterator[dict[str, DataSource]]:
    """Reuse or import one golden image per Windows Server version."""
    with ExitStack() as stack:
        sources = {}
        for version in dict.fromkeys(version for version, _ in WINDOWS_VMS.values()):
            os_dict = get_windows_os_dict(windows_version=f"win-{version}")
            assert os_dict, f"Windows Server {version} must be configured in the suite's Windows OS matrix"
            sources[version] = stack.enter_context(
                cm=contextmanager(func=get_or_create_golden_image_data_source)(
                    admin_client=admin_client,
                    golden_images_namespace=golden_images_namespace,
                    os_dict=os_dict,
                )
            )
        yield sources


@fixture(scope="class")
def wsfc_network(admin_client: DynamicClient, namespace: Namespace) -> Iterator[str]:
    """Use a private OVN overlay because masquerade addresses repeat across guests."""
    name = unique_name(name=CLUSTER_INTERFACE)
    with network_nad(
        nad_type=FLAT_OVERLAY_STR,
        topology=FLAT_OVERLAY_STR,
        network_name=name,
        nad_name=name,
        namespace=namespace,
        client=admin_client,
    ) as nad:
        yield nad.name


@fixture(scope="class")
def created_shared_iscsi_vms(
    unprivileged_client: DynamicClient,
    namespace: Namespace,
    workers_with_iscsi_prerequisites: list[Node],
    shared_iscsi_luns: dict[str, str],
    windows_data_sources: dict[str, DataSource],
    windows_boot_storage_class: str,
    enabled_scsi_persistent_reservations: None,
    wsfc_network: str,
) -> Iterator[list[VirtualMachineForTests]]:
    """Create the three Windows VMs with both LUNs attached and own their cleanup."""
    with ExitStack() as stack:
        vms = []
        claim_names = list(shared_iscsi_luns)
        for (name, (version, preference)), worker in zip(
            WINDOWS_VMS.items(), workers_with_iscsi_prerequisites, strict=True
        ):
            vm = stack.enter_context(
                cm=WindowsVmWithSharedLuns(
                    name=name,
                    namespace=namespace.name,
                    client=unprivileged_client,
                    shared_lun_names=claim_names,
                    data_volume_template=data_volume_template_with_source_ref_dict(
                        data_source=windows_data_sources[version], storage_class=windows_boot_storage_class
                    ),
                    disk_type=WINDOWS_ROOT_DISK_BUS,
                    networks={CLUSTER_INTERFACE: wsfc_network},
                    interfaces=[MANAGEMENT_NETWORK, CLUSTER_INTERFACE],
                    interfaces_types={MANAGEMENT_NETWORK: MASQUERADE_INTERFACE},
                    node_selector=get_node_selector_dict(node_selector=worker.hostname),
                    os_flavor=OS_FLAVOR_WINDOWS,
                    cpu_cores=WINDOWS_CPU_CORES,
                    cpu_sockets=WINDOWS_CPU_SOCKETS,
                    memory_guest=WINDOWS_MEMORY,
                    eviction_strategy=ES_NONE,
                    vm_preference=VirtualMachineClusterPreference(client=unprivileged_client, name=preference),
                )
            )
            vms.append(vm)
        yield vms


@fixture(scope="class")
def started_shared_iscsi_vms(created_shared_iscsi_vms: list[VirtualMachineForTests]) -> list[VirtualMachineForTests]:
    """Check the newly created VMs and request startup for all of them."""
    for vm in created_shared_iscsi_vms:
        assert_vm_not_error_status(vm=vm)
        vm.start()
    return created_shared_iscsi_vms


@fixture(scope="class")
def shared_iscsi_vms_with_ready_boot_disks(
    started_shared_iscsi_vms: list[VirtualMachineForTests],
) -> list[VirtualMachineForTests]:
    """Wait for each Windows VM's boot DataVolume."""
    for vm in started_shared_iscsi_vms:
        boot_disk = vm.instance.spec.dataVolumeTemplates[0]
        DataVolume(client=vm.client, namespace=vm.namespace, name=boot_disk.metadata.name).wait_for_dv_success(
            timeout=TIMEOUT_30MIN
        )
    return started_shared_iscsi_vms


@fixture(scope="class")
def running_shared_iscsi_vms(
    shared_iscsi_vms_with_ready_boot_disks: list[VirtualMachineForTests],
) -> list[VirtualMachineForTests]:
    """Wait for the Windows VMIs to be running with interfaces ready."""
    for vm in shared_iscsi_vms_with_ready_boot_disks:
        wait_for_running_vm(vm=vm, check_ssh_connectivity=False)
    return shared_iscsi_vms_with_ready_boot_disks


@fixture(scope="class")
def ready_windows_guests(running_shared_iscsi_vms: list[VirtualMachineForTests]) -> list[VirtualMachineForTests]:
    """Wait for each guest to accept SSH and report the expected Windows Server version."""
    versions_by_preference = {preference: version for version, preference in WINDOWS_VMS.values()}
    for vm in running_shared_iscsi_vms:
        wait_for_windows_vm(vm=vm, version=versions_by_preference[vm.vm_preference.name])
    return running_shared_iscsi_vms


@fixture(scope="class")
def domain_guests(ready_windows_guests: list[VirtualMachineForTests]) -> dict[str, VirtualMachineForTests]:
    """Assign private IPs and register only the cluster interface in DNS."""
    guests = dict(zip(WINDOWS_VMS, ready_windows_guests, strict=True))
    for name, vm in guests.items():
        mac = get_vmi_mac_address_by_iface_name(vmi=vm.vmi, iface_name=CLUSTER_INTERFACE)
        address = GUEST_IPS[name]
        LOGGER.info(f"Configuring {vm.name} on the WSFC network with {address}")
        run_powershell_commands(
            ssh_exec=vm.ssh_exec,
            script=CONFIGURE_CLUSTER_NETWORK_SCRIPT.format(
                mac=mac.replace(":", "-"), address=address, prefix_length=CLUSTER_SUBNET.prefixlen, dc_ip=DC_IP
            ),
        )
    return guests


@fixture(scope="class")
def domain_controller(domain_guests: dict[str, VirtualMachineForTests]) -> VirtualMachineForTests:
    """Create the test forest on Windows Server 2025."""
    controller = domain_guests[DC_NAME]
    LOGGER.info(f"Creating {DOMAIN} on {controller.name}")
    run_powershell_commands(
        ssh_exec=controller.ssh_exec,
        input_data=token_urlsafe(nbytes=24) + "aA1!",
        timeout=TIMEOUT_25MIN,
        script=CREATE_DOMAIN_SCRIPT,
    )
    reboot_into_domain(vm=controller, readiness_check=DOMAIN_CONTROLLER_READY_SCRIPT)
    return controller


@fixture(scope="class")
def domain_members(
    domain_controller: VirtualMachineForTests, domain_guests: dict[str, VirtualMachineForTests]
) -> dict[str, VirtualMachineForTests]:
    """Join the two Windows Server 2019 guests with Failover Clustering installed."""
    members = {name: domain_guests[name] for name in NODE_NAMES}
    for name, vm in members.items():
        LOGGER.info(f"Joining {vm.name} to {DOMAIN} as {name}")
        run_powershell_commands(
            ssh_exec=vm.ssh_exec,
            input_data=domain_controller.password,
            timeout=TIMEOUT_25MIN,
            script=JOIN_DOMAIN_SCRIPT.format(name=name, domain=DOMAIN, netbios=DOMAIN_NETBIOS),
        )
        reboot_into_domain(
            vm=vm,
            readiness_check=DOMAIN_MEMBER_READY_SCRIPT.format(name=name, domain=DOMAIN, dc_ip=DC_IP),
        )
    return members


@fixture(scope="class")
def wsfc_cluster(domain_members: dict[str, VirtualMachineForTests]) -> dict[str, VirtualMachineForTests]:
    """Form the cluster without claiming any disks automatically."""
    LOGGER.info(f"Creating {CLUSTER_NAME} on {NODE_NAMES}")
    run_powershell_commands(
        ssh_exec=domain_members[NODE_NAMES[0]].ssh_exec,
        timeout=TIMEOUT_10MIN,
        script=CREATE_CLUSTER_SCRIPT,
    )
    return domain_members


@fixture(scope="class")
def wsfc_with_shared_luns(
    wsfc_cluster: dict[str, VirtualMachineForTests], shared_iscsi_luns: dict[str, str]
) -> dict[str, VirtualMachineForTests]:
    """Bring only the LUNs matched on both nodes online as cluster disks."""
    identities = shared_windows_lun_ids(vms=list(wsfc_cluster.values()), shared_iscsi_luns=shared_iscsi_luns)
    LOGGER.info(f"Adding {list(identities)} to {CLUSTER_NAME}")
    run_powershell_commands(
        ssh_exec=wsfc_cluster[NODE_NAMES[0]].ssh_exec,
        script=ADD_CLUSTER_DISKS_SCRIPT,
        input_data=dumps(list(identities.values())),
        timeout=TIMEOUT_10MIN,
    )
    return wsfc_cluster
