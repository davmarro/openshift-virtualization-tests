"""Guest and shared LUN settings for WSFC tests."""

from libs.net.ip import random_ipv4_address

SHARED_LUNS = {"scsi-lun1": "50Gi", "scsi-lun2": "70Gi"}
TRIDENT_ISCSI_STORAGE_CLASS = "trident-csi-iscsi"
TRIDENT_CSI_PROVISIONER = "csi.trident.netapp.io"
PERSISTENT_RESERVATION_CONFIGURATION = "persistentReservationConfiguration"
WINDOWS_SERVER_2019 = "2019"
WINDOWS_SERVER_2025 = "2025"
WINDOWS_2K19_PREFERENCE = "windows.2k19"
WINDOWS_2K25_PREFERENCE = "windows.2k25"
WINDOWS_VMS = {
    "vm-wsc1": (WINDOWS_SERVER_2025, WINDOWS_2K25_PREFERENCE),
    "vm-wsc2": (WINDOWS_SERVER_2019, WINDOWS_2K19_PREFERENCE),
    "vm-wsc3": (WINDOWS_SERVER_2019, WINDOWS_2K19_PREFERENCE),
}
WINDOWS_MEMORY = "16Gi"
WINDOWS_CPU_CORES = 2
# The Windows Server preference validates CPU topology and requires an explicit socket count.
WINDOWS_CPU_SOCKETS = 1
WINDOWS_ROOT_DISK_BUS = "sata"
MANAGEMENT_NETWORK = "default"
MASQUERADE_INTERFACE = "masquerade"
SHARED_DISK_CACHE = "none"
SHARED_DISK_ERROR_POLICY = "report"

ISCSID_STATUS_COMMAND = "systemctl is-active iscsid.service iscsid.socket"
MULTIPATHD_STATUS_COMMAND = "systemctl is-active multipathd.service"
SYSTEMD_ACTIVE_STATE = "active"
MULTIPATH_CONFIG_COMMAND = "multipathd show config"
MULTIPATH_DEFAULTS_PATTERN = r"(?m)^defaults[ \t]*\{([^}]*)\}"
MULTIPATH_FIND_DISABLED_PATTERN = r'(?m)^[ \t]+find_multipaths[ \t]+"?(?:no|off)"?[ \t]*$'
MULTIPATH_RESERVATION_KEY_FILE_PATTERN = r'(?m)^[ \t]+reservation_key[ \t]+"?file"?[ \t]*$'

VIRT_LAUNCHER_COMPUTE_CONTAINER = "compute"
LIBVIRT_USER_DISK_ALIAS_PREFIX = "ua-"
MULTIPATH_UUID_PREFIX = "mpath-"
BLOCK_DEVICE_NUMBER_SEPARATOR = ":"
MULTIPATH_FIELD_SEPARATOR = "|"
HEALTHY_ISCSI_PATH = ("scsi:iscsi", "active", "running", "ready")
BLOCK_DEVICE_NUMBER_COMMAND = ("stat", "-L", "-c", "%t:%T")
MULTIPATH_UUID_COMMAND = "cat /sys/dev/block/{major}:{minor}/dm/uuid"
# WWID, path device, protocol, device-mapper state, device state, checker state.
_MULTIPATH_PATH_FORMAT = MULTIPATH_FIELD_SEPARATOR.join(("%w", "%d", "%P", "%t", "%o", "%T"))
MULTIPATH_PATHS_COMMAND = f'multipathd show paths raw format "{_MULTIPATH_PATH_FORMAT}"'

WINDOWS_LUN_INVENTORY_SCRIPT = (
    "$disks = @(Get-Disk | Where-Object { -not $_.IsBoot -and -not $_.IsSystem } | Select-Object Size,UniqueId);"
    " ConvertTo-Json -InputObject $disks -Compress"
)

READ_KEYS_COMMAND = "mpathpersist --in --read-keys {device}"
READ_RESERVATION_COMMAND = "mpathpersist --in --read-reservation {device}"
# Match only key lines, never the PR generation counter in the header.
REGISTERED_KEY_PATTERN = r"(?mi)^[ \t]*(0x[0-9a-f]+)[ \t]*$"
RESERVATION_KEY_PATTERN = r"(?mi)^[ \t]*Key\s*=\s*(0x[0-9a-f]+)[ \t]*$"

# Static guest addresses are local to the class-scoped, IPAM-less network.
CLUSTER_INTERFACE = "wsfc"
CLUSTER_SUBNET = random_ipv4_address(net_seed=0, host_address=0).network
GUEST_IPS = {name: CLUSTER_SUBNET[index] for index, name in enumerate(WINDOWS_VMS, start=1)}
(DC_NAME,) = (name for name, (version, _) in WINDOWS_VMS.items() if version == WINDOWS_SERVER_2025)
NODE_NAMES = [name for name, (version, _) in WINDOWS_VMS.items() if version == WINDOWS_SERVER_2019]
DC_IP = GUEST_IPS[DC_NAME]
DOMAIN = "wsfc.test"
DOMAIN_NETBIOS = "WSFC"
CLUSTER_NAME = "wsfc-cluster"
CLUSTER_IP = CLUSTER_SUBNET[-2]
NODE_UP = "Up"

CONFIGURE_CLUSTER_NETWORK_SCRIPT = """
$nic = Get-NetAdapter | Where-Object MacAddress -eq '{mac}'
New-NetIPAddress -InterfaceIndex $nic.ifIndex -IPAddress '{address}' -PrefixLength {prefix_length}
Get-NetAdapter | ForEach-Object {{
    Set-DnsClient -InterfaceIndex $_.ifIndex -RegisterThisConnectionsAddress ($_.ifIndex -eq $nic.ifIndex)
    Set-DnsClientServerAddress -InterfaceIndex $_.ifIndex -ServerAddresses '{dc_ip}'
}}
"""

CREATE_DOMAIN_SCRIPT = f"""
$roles = Install-WindowsFeature AD-Domain-Services,DNS -IncludeManagementTools
if (-not $roles.Success) {{ throw "AD DS installation failed: $($roles.ExitCode)" }}
$dns = Get-DnsServerSetting -All
$dns.ListeningIPAddress = @('{DC_IP}')
Set-DnsServerSetting -InputObject $dns
$recovery = ConvertTo-SecureString $InputData -AsPlainText -Force
$forest = Install-ADDSForest -DomainName '{DOMAIN}' -DomainNetbiosName '{DOMAIN_NETBIOS}' -InstallDns `
    -SafeModeAdministratorPassword $recovery -NoRebootOnCompletion -Force
if ($forest.Status -ne 'Success') {{ throw "Domain promotion failed: $($forest.Context)" }}
"""

DOMAIN_CONTROLLER_READY_SCRIPT = f"""
Get-ADDomain -Identity '{DOMAIN}' -Server localhost
Get-SmbShare -Name SYSVOL,NETLOGON
Resolve-DnsName '_ldap._tcp.dc._msdcs.{DOMAIN}' -Type SRV -Server '{DC_IP}' -DnsOnly
"""

JOIN_DOMAIN_SCRIPT = """
$role = Install-WindowsFeature Failover-Clustering -IncludeManagementTools
if (-not $role.Success) {{ throw "Failover Clustering installation failed: $($role.ExitCode)" }}
$password = ConvertTo-SecureString $InputData -AsPlainText -Force
$admin = [PSCredential]::new("{netbios}\\$env:USERNAME", $password)
Add-Computer -DomainName '{domain}' -NewName '{name}' -Credential $admin -Force
"""

DOMAIN_MEMBER_READY_SCRIPT = """
if (-not (Test-ComputerSecureChannel)) {{ throw 'No domain trust for {name}' }}
Resolve-DnsName '{name}.{domain}' -Type A -Server '{dc_ip}' -DnsOnly
"""

CREATE_CLUSTER_SCRIPT = f"""
$management = (Get-NetIPConfiguration | Where-Object IPv4DefaultGateway).InterfaceIndex
$subnet = Get-NetRoute -InterfaceIndex $management -AddressFamily IPv4 | Where-Object {{
    $_.NextHop -eq '0.0.0.0' -and $_.DestinationPrefix -notlike '*/32' -and $_.DestinationPrefix -ne '224.0.0.0/4'
}}
New-Cluster -Name '{CLUSTER_NAME}' -Node {",".join(NODE_NAMES)} -StaticAddress '{CLUSTER_IP}' `
    -IgnoreNetwork $subnet.DestinationPrefix -NoStorage
"""

ADD_CLUSTER_DISKS_SCRIPT = """\
# Use only the disposable, uninitialized data disks matched on both guests.
$ids = ConvertFrom-Json $InputData
$disks = @(Get-Disk | Where-Object {
    -not $_.IsBoot -and -not $_.IsSystem -and $_.PartitionStyle -eq 'RAW' -and $_.UniqueId.Trim() -in $ids
})
if ($disks.Count -ne $ids.Count) { throw "Expected RAW disks $ids, found $($disks.UniqueId)" }

foreach ($disk in $disks) {
    Set-Disk -Number $disk.Number -IsOffline $false
    Set-Disk -Number $disk.Number -IsReadOnly $false
    Initialize-Disk -Number $disk.Number -PartitionStyle GPT
    New-Partition -DiskNumber $disk.Number -UseMaximumSize |
        Format-Volume -FileSystem NTFS -Confirm:$false | Out-Null
    Set-Disk -Number $disk.Number -IsOffline $true
}

$available = @(Get-ClusterAvailableDisk | Where-Object Number -in $disks.Number)
if ($available.Count -ne $disks.Count) {
    throw "Expected shared disks $($disks.Number), WSFC found $($available.Number)"
}
foreach ($disk in $available) {
    $resource = $disk | Add-ClusterDisk
    $online = $resource | Start-ClusterResource
    if ($online.State -ne 'Online') { throw "$($resource.Name) is $($online.State), expected Online" }
}
"""

CLUSTER_NODE_STATES_SCRIPT = """
$states = @{}
Get-ClusterNode | ForEach-Object { $states[$_.Name.ToLowerInvariant()] = $_.State.ToString() }
$states | ConvertTo-Json -Compress
"""
