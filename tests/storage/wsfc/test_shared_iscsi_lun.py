"""Shared iSCSI storage validation for Windows Server Failover Clustering."""

from __future__ import annotations

from json import loads
from typing import TYPE_CHECKING

from pytest import mark

from tests.storage.wsfc.constants import CLUSTER_NODE_STATES_SCRIPT, NODE_NAMES, NODE_UP
from tests.storage.wsfc.utils import shared_windows_lun_ids, verify_lun_reservation, verify_vm_lun_multipath
from utilities.windows import run_powershell_commands

if TYPE_CHECKING:
    from kubernetes.dynamic import DynamicClient
    from ocp_resources.pod import Pod

    from utilities.virt import VirtualMachineForTests


@mark.tier3
@mark.special_infra
@mark.windows
@mark.high_resource_vm
@mark.usefixtures("wsfc_with_shared_luns")
class TestSharedIscsiLuns:
    """
    Verify shared Trident iSCSI LUNs on the workers, in Windows and in the failover cluster.

    Markers:
        - tier3: Requires three workers with access to a Trident iSCSI multipath backend.
        - special_infra: Requires a Trident iSCSI StorageClass and workers configured for iSCSI multipath.
        - windows: Requires Windows Server golden images.
        - high_resource_vm: Runs three Windows VMs with 16 GiB each.

    Preconditions:
        - Trident iSCSI provides a ReadWriteMany Block StorageClass with the Delete reclaim policy.
        - On all three workers, multipathd and either iscsid.service or iscsid.socket are active.
        - The multipath defaults include find_multipaths no and reservation_key file.
        - Two shared ReadWriteMany Block LUNs of 50 GiB and 70 GiB are attached with SCSI persistent reservations enabled.
        - One Windows Server 2025 VM and two Windows Server 2019 VMs run on separate workers.
        - The Windows Server 2025 domain controller provides Active Directory and DNS on an isolated network.
        - The two Windows Server 2019 domain members form a failover cluster with both shared LUNs online.
    """

    def test_shared_iscsi_lun_host_multipath(
        self,
        admin_client: DynamicClient,
        workers_utility_pods: list[Pod],
        running_shared_iscsi_vms: list[VirtualMachineForTests],
        shared_iscsi_luns: dict[str, str],
    ) -> None:
        """
        Verify that every worker provides multipath access to the same two iSCSI LUNs.

        Jira: https://redhat.atlassian.net/browse/CNV-83048  # <skip-jira-utils-check>

        Preconditions:
            - Each of the three Windows VMs has both shared LUNs attached.

        Steps:
            1. Check the host multipath maps for both LUNs attached to each VM.

        Expected:
            - Each LUN has the same WWID across workers and at least two healthy iSCSI paths on each worker.
        """
        expected_wwids: dict[str, str] = {}
        for vm in running_shared_iscsi_vms:
            wwid_by_lun = {
                lun_name: verify_vm_lun_multipath(
                    vm=vm, lun_name=lun_name, admin_client=admin_client, utility_pods=workers_utility_pods
                )
                for lun_name in shared_iscsi_luns
            }
            assert len(set(wwid_by_lun.values())) == len(shared_iscsi_luns), (
                f"{vm.name}: shared LUN WWIDs must be distinct, got {wwid_by_lun}"
            )
            expected_wwids = expected_wwids or wwid_by_lun
            assert wwid_by_lun == expected_wwids, f"{vm.name}: expected WWIDs {expected_wwids}, got {wwid_by_lun}"

    def test_windows_vms_see_shared_iscsi_luns(
        self, ready_windows_guests: list[VirtualMachineForTests], shared_iscsi_luns: dict[str, str]
    ) -> None:
        """
        Verify that three Windows Server guests see the same two shared LUNs.

        Jira: https://redhat.atlassian.net/browse/CNV-83048  # <skip-jira-utils-check>

        Preconditions:
            - All Windows guests accept SSH using the test credentials.

        Steps:
            1. Read the Windows disk inventory for both LUNs on each VM.

        Expected:
            - All three guests report matching disk identities and the expected capacities for both shared LUNs.
        """
        shared_windows_lun_ids(vms=ready_windows_guests, shared_iscsi_luns=shared_iscsi_luns)

    def test_wsfc_nodes_healthy(self, wsfc_cluster: dict[str, VirtualMachineForTests]) -> None:
        """
        Verify that both Windows Server 2019 domain members are healthy cluster nodes.

        Jira: https://redhat.atlassian.net/browse/CNV-102998  # <skip-jira-utils-check>

        Preconditions:
            - Both Windows Server 2019 members have joined the Windows Server 2025 domain.

        Steps:
            1. Query the cluster membership and node states from each member.

        Expected:
            - Both members report exactly the two expected nodes in the Up state.
        """
        expected = {name: NODE_UP for name in NODE_NAMES}
        for vm in wsfc_cluster.values():
            states = loads(s=run_powershell_commands(ssh_exec=vm.ssh_exec, script=CLUSTER_NODE_STATES_SCRIPT))
            assert states == expected, f"{vm.name}: expected cluster nodes {expected}, got {states}"

    def test_wsfc_lun_reservations(
        self,
        admin_client: DynamicClient,
        workers_utility_pods: list[Pod],
        wsfc_cluster: dict[str, VirtualMachineForTests],
        shared_iscsi_luns: dict[str, str],
    ) -> None:
        """
        Verify that WSFC registers and acquires a SCSI-3 persistent reservation on each shared LUN.

        Jira: https://redhat.atlassian.net/browse/CNV-102998  # <skip-jira-utils-check>

        Preconditions:
            - The 50 GiB and 70 GiB shared LUNs are online as cluster disks.
            - The workers hosting the two cluster nodes provide mpathpersist.

        Steps:
            1. Read the registered keys and the active reservation on each LUN from the workers.

        Expected:
            - Each LUN has an active reservation held by a registered key.
        """
        for vm in wsfc_cluster.values():
            for lun_name in shared_iscsi_luns:
                verify_lun_reservation(
                    vm=vm, lun_name=lun_name, admin_client=admin_client, utility_pods=workers_utility_pods
                )
