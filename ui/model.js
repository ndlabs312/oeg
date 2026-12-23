'use strict';

/* Draft document helpers and the section spec for the configuration form.
   Classic script: everything hangs off window.OegModel so app.js and form.js
   can use it without a bundler. The spec covers the fields Phase 0 edits
   (system, interfaces, routes). Later phases append sections; unknown keys
   on a loaded document are preserved by loadDocument/serialize. */

const NAME_RE = /^[a-z0-9][a-z0-9_-]{0,30}$/;
const HOST_RE = /^[a-zA-Z0-9]([a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?$/;
const MAC_RE = /^([0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}$/;

function isIp(value) {
  if (typeof value !== 'string' || !value) return false;
  if (value.includes(':')) {
    const halves = value.split('::');
    if (halves.length > 2) return false;
    return halves.every(half => half === '' || half.split(':').every(part => /^[0-9a-fA-F]{0,4}$/.test(part)));
  }
  const parts = value.split('.');
  return parts.length === 4 && parts.every(part => /^\d{1,3}$/.test(part) && Number(part) <= 255);
}

function isCidr(value) {
  if (typeof value !== 'string') return false;
  const slash = value.lastIndexOf('/');
  if (slash < 1) return false;
  const length = Number(value.slice(slash + 1));
  return isIp(value.slice(0, slash)) && Number.isInteger(length) && length >= 0 && length <= 128;
}

function emptyDocument() {
  return {
    system: {hostname: 'oeg', timezone: 'UTC', ntp: []},
    interfaces: [],
    routes: [],
  };
}

function loadDocument(doc) {
  const copy = doc && typeof doc === 'object' ? structuredClone(doc) : emptyDocument();
  delete copy._warnings;
  if (!copy.system || typeof copy.system !== 'object') copy.system = {hostname: '', timezone: 'UTC'};
  if (!Array.isArray(copy.system.ntp)) copy.system.ntp = [];
  if (!Array.isArray(copy.interfaces)) copy.interfaces = [];
  if (!Array.isArray(copy.routes)) copy.routes = [];
  return copy;
}

/* Lists the form owns. An empty one means the operator added nothing, so it
   is omitted on the way out. A non-empty list, and every key not listed here,
   is kept verbatim — including keys the form does not edit. This tuple is
   mirrored by tests/test_ui_contract.py OWNED_EMPTY; keep the two identical. */
const OWNED_EMPTY = [
  ['system', 'ntp'],
  ['interfaces'],
  ['routes'],
  ['dhcp', 'scopes'],
  ['dns', 'forwarders'],
  ['dns', 'records'],
  ['firewall', 'zones'],
  ['firewall', 'policies'],
  ['firewall', 'nat'],
  ['vpn', 'tunnels'],
  ['routing', 'bgp', 'advertise'],
  ['routing', 'bgp', 'peers'],
  ['routing', 'ospf', 'areas'],
  ['routing', 'bfd', 'peers'],
  ['ha', 'vrrp'],
  ['link_monitor'],
  ['monitoring', 'snmp', 'managers'],
  ['logging', 'syslog'],
];

function pruneEmpty(doc) {
  for (const path of OWNED_EMPTY) {
    let cursor = doc;
    for (let i = 0; i < path.length - 1; i += 1) {
      cursor = cursor?.[path[i]];
    }
    const key = path[path.length - 1];
    if (cursor && Array.isArray(cursor[key]) && cursor[key].length === 0) delete cursor[key];
  }
  // A container left with nothing in it is the same "operator added nothing".
  for (const key of ['dhcp', 'dns', 'firewall', 'vpn', 'ha', 'monitoring', 'logging']) {
    if (doc[key] && typeof doc[key] === 'object' && !Object.keys(doc[key]).length) delete doc[key];
  }
  if (doc.routing && typeof doc.routing === 'object') {
    for (const key of ['bgp', 'ospf', 'bfd']) {
      if (doc.routing[key] && !Object.keys(doc.routing[key]).length) delete doc.routing[key];
    }
    if (!Object.keys(doc.routing).length) delete doc.routing;
  }
  if (doc.diagnostics && typeof doc.diagnostics === 'object') {
    for (const key of ['capture', 'tftp']) {
      if (doc.diagnostics[key] && !Object.keys(doc.diagnostics[key]).length) delete doc.diagnostics[key];
    }
    if (!Object.keys(doc.diagnostics).length) delete doc.diagnostics;
  }
  if (doc.auth && typeof doc.auth === 'object') {
    for (const key of ['radius', 'portal']) {
      if (doc.auth[key] && !Object.keys(doc.auth[key]).length) delete doc.auth[key];
    }
    if (!Object.keys(doc.auth).length) delete doc.auth;
  }
  if (doc.system && Object.keys(doc.system).length === 0) delete doc.system;
}

function serialize(draft) {
  const copy = structuredClone(draft || {});
  delete copy._warnings;
  pruneEmpty(copy);
  return copy;
}

/* path is dotted, with [] for a list the renderer repeats. `ref` names a
   draft list whose entries fill a <select>. Advisory checks only — the
   server remains the authority for family, subnet and reference rules. */
const sectionSpecs = [
  {
    id: 'system',
    title: 'System',
    help: 'Hostname, clock, and time sources.',
    fields: [
      {key: 'hostname', type: 'hostname', label: 'Hostname', required: true,
        help: 'Letters, digits and hyphen. This is the name the gateway reports.'},
      {key: 'timezone', type: 'text', label: 'Timezone',
        help: 'Passed through to the system clock configuration. UTC is the usual lab value.'},
      {key: 'ntp', type: 'list', item: 'ip-or-host', label: 'NTP servers',
        help: 'IP address or hostname, one per row. Leave empty to set none.'},
    ],
  },
  {
    id: 'interfaces',
    title: 'Interfaces',
    help: 'One row per gateway interface. Names are referenced by routes, DHCP and zones.',
    list: true,
    addLabel: 'Add interface',
    fields: [
      {key: 'name', type: 'name', label: 'Name', required: true,
        help: 'Lowercase name, used by routes and zones. Example: wan1.'},
      {key: 'device', type: 'text', label: 'Device', required: true,
        help: 'Kernel device: eth0, ens3, enp1s0, bond0, vlan10, tun0.'},
      {key: 'address', type: 'ip', label: 'Address', required: true,
        help: 'Interface address. 0.0.0.0 with the DHCP box means the platform requests a lease.'},
      {key: 'prefix', type: 'integer', label: 'Prefix', required: true, min: 0, max: 128,
        help: 'Prefix length, 0 to 32 for IPv4 and 0 to 128 for IPv6.'},
      {key: 'role', type: 'select', label: 'Role', required: true,
        options: ['lan', 'wan', 'dmz'], help: 'lan, wan, or dmz.'},
      {key: 'wan', type: 'checkbox', label: 'DHCP on this WAN',
        help: 'Set with address 0.0.0.0 when the platform should request a lease instead of using a static address.'},
    ],
  },
  {
    id: 'routes',
    title: 'Routes',
    help: 'Static routes. The interface must already exist above.',
    list: true,
    addLabel: 'Add route',
    fields: [
      {key: 'dst', type: 'cidr', label: 'Destination', required: true,
        help: 'Network in CIDR form, such as 0.0.0.0/0 or 2001:db8::/32.'},
      {key: 'via', type: 'ip', label: 'Next hop', required: true, help: 'Gateway address. Same family as the destination.'},
      {key: 'iface', type: 'ref', label: 'Interface', required: true, ref: 'interfaces',
        placeholder: 'Select an interface', help: 'Name of an interface defined above.'},
    ],
  },
  {
    id: 'dhcp',
    title: 'DHCP',
    help: 'Address scopes handed out on a LAN interface. The range must sit inside that interface subnet; the gateway checks that.',
    fields: [
      {key: 'scopes', type: 'objects', label: 'Scopes', addLabel: 'Add scope', fields: [
        {key: 'interface', type: 'ref', label: 'Interface', required: true, ref: 'interfaces',
          placeholder: 'Select an interface', help: 'Interface this scope serves.'},
        {key: 'range', type: 'pair', label: 'Range', required: true,
          help: 'First and last address handed out. Both must be inside the interface subnet.'},
        {key: 'gateway', type: 'ip', label: 'Gateway', help: 'Required for an IPv4 scope. Usually the interface address.'},
        {key: 'dns', type: 'list', item: 'ip', label: 'DNS servers', addLabel: 'Add DNS server',
          help: 'Recursive resolvers advertised to clients.'},
        {key: 'domain', type: 'text', label: 'Domain', help: 'Search domain advertised with the lease.'},
        {key: 'lease', type: 'text', label: 'Lease', help: 'A number of seconds, or a dnsmasq value such as 12h. Empty uses the platform default.'},
        {key: 'reservations', type: 'objects', label: 'Reservations', addLabel: 'Add reservation', fields: [
          {key: 'mac', type: 'mac', label: 'MAC', required: true, help: 'aa:bb:cc:dd:ee:ff'},
          {key: 'address', type: 'ip', label: 'Address', required: true, help: 'Inside the scope range or the interface subnet.'},
        ]},
      ]},
    ],
  },
  {
    id: 'dns',
    title: 'DNS',
    help: 'Forwarders and local name records served by the gateway.',
    fields: [
      {key: 'forwarders', type: 'list', item: 'ip', label: 'Forwarders', addLabel: 'Add forwarder',
        help: 'Upstream resolvers, one IP per row.'},
      {key: 'local_domain', type: 'text', label: 'Local domain', help: 'Domain appended to bare record names.'},
      {key: 'records', type: 'objects', label: 'Records', addLabel: 'Add record', fields: [
        {key: 'name', type: 'name', label: 'Name', required: true, help: 'Bare hostname, such as printer. No dots.'},
        {key: 'type', type: 'select', label: 'Type', required: true, options: ['A', 'AAAA', 'CNAME']},
        {key: 'value', type: 'text', label: 'Value', required: true, help: 'IPv4 for A, IPv6 for AAAA, or a target name for CNAME.'},
      ]},
    ],
  },
  {
    id: 'firewall',
    title: 'Firewall',
    help: 'Zones group interfaces. Policies and NAT name zones, not interfaces.',
    fields: [
      {key: 'zones', type: 'objects', label: 'Zones', addLabel: 'Add zone', fields: [
        {key: 'name', type: 'name', label: 'Name', required: true, help: 'Lowercase name, referenced by policies and NAT.'},
        {key: 'interfaces', type: 'list', item: 'text', label: 'Member interfaces', addLabel: 'Add member',
          help: 'Interface names defined above. A zone needs at least one.'},
      ]},
      {key: 'policies', type: 'objects', label: 'Policies', addLabel: 'Add policy', fields: [
        {key: 'name', type: 'name', label: 'Name', required: true},
        {key: 'from', type: 'ref', label: 'From zone', required: true, ref: 'zones', placeholder: 'Select a zone'},
        {key: 'to', type: 'ref', label: 'To zone', required: true, ref: 'zones', placeholder: 'Select a zone'},
        {key: 'action', type: 'select', label: 'Action', required: true, options: ['accept', 'drop', 'reject']},
        {key: 'services', type: 'objects', label: 'Services', addLabel: 'Add service',
          help: 'Omit the list to match every service. A service narrows the policy by protocol and, optionally, port and addresses.',
          fields: [
            {key: 'proto', type: 'select', label: 'Protocol', required: true, options: ['tcp', 'udp', 'icmp', 'any']},
            {key: 'port', type: 'integer', label: 'Port', min: 1, max: 65535, help: 'Single port. Leave empty for any port.'},
            {key: 'ports', type: 'list', item: 'integer', label: 'Port list', addLabel: 'Add port',
              help: 'Used instead of the single port when a service covers several. TCP or UDP only.'},
            {key: 'src', type: 'cidr', label: 'Source', help: 'Optional source network.'},
            {key: 'dst', type: 'cidr', label: 'Destination', help: 'Optional destination network.'},
          ]},
      ]},
      {key: 'nat', type: 'objects', label: 'NAT', addLabel: 'Add NAT rule', fields: [
        {key: 'from', type: 'ref', label: 'From zone', required: true, ref: 'zones', placeholder: 'Select a zone'},
        {key: 'to', type: 'ref', label: 'To zone', required: true, ref: 'zones', placeholder: 'Select a zone'},
        {key: 'action', type: 'select', label: 'Action', required: true, options: ['masquerade'],
          help: 'Masquerade is the only action this release applies.'},
      ]},
    ],
  },
  {
    id: 'vpn',
    title: 'IPsec',
    help: 'Tunnels need a pre-shared key or a CA. The key is masked and is not shown again after you leave the field.',
    fields: [
      {key: 'ca', type: 'group', label: 'Certificate authority',
        help: 'Leave every field empty to use pre-shared keys instead. A tunnel with neither a key nor a CA is rejected.',
        fields: [
          {key: 'name', type: 'name', label: 'Name', help: 'CA name. Set this, plus the paths, to use certificates.'},
          {key: 'cert', type: 'path', label: 'CA certificate', help: 'Absolute path to the CA certificate on the gateway.'},
          {key: 'node_cert', type: 'path', label: 'Node certificate', help: 'Absolute path to this node certificate.'},
          {key: 'node_key', type: 'path', label: 'Node key', help: 'Absolute path to this node private key.'},
        ]},
      {key: 'tunnels', type: 'objects', label: 'Tunnels', addLabel: 'Add tunnel', fields: [
        {key: 'name', type: 'name', label: 'Name', required: true},
        {key: 'type', type: 'select', label: 'Type', required: true, options: ['hub', 'spoke', 'mesh']},
        {key: 'local', type: 'ip', label: 'Local', required: true, help: 'This gateway address for the tunnel.'},
        {key: 'remote', type: 'ip', label: 'Remote', required: true, help: 'Peer address. A hub waiting for anyone uses 0.0.0.0.'},
        {key: 'psk', type: 'text', secret: true, label: 'Pre-shared key',
          help: 'Masked. Leave empty when the CA above authenticates the tunnel. Not echoed in status text.'},
        {key: 'subnets', type: 'objects', label: 'Traffic selectors', addLabel: 'Add selector',
          help: 'At least one local/remote network pair.',
          fields: [
            {key: 'local', type: 'cidr', label: 'Local network', required: true},
            {key: 'remote', type: 'cidr', label: 'Remote network', required: true},
          ]},
      ]},
    ],
  },
  {
    id: 'routing',
    title: 'Routing',
    help: 'BGP, OSPF, and BFD. Leave a block empty and it is omitted from the staged document.',
    fields: [
      {key: 'bgp', type: 'group', label: 'BGP', fields: [
        {key: 'asn', type: 'integer', label: 'Local ASN', required: true, min: 1, max: 4294967295},
        {key: 'router_id', type: 'ip', label: 'Router ID', help: 'Optional. IPv4 address identifying this router.'},
        {key: 'advertise', type: 'list', item: 'cidr', label: 'Advertise', addLabel: 'Add network',
          help: 'Local networks this router originates. The renderer reads this list; the schema does not constrain it yet.'},
        {key: 'peers', type: 'objects', label: 'Peers', addLabel: 'Add peer', fields: [
          {key: 'address', type: 'ip', label: 'Address', required: true},
          {key: 'asn', type: 'integer', label: 'Peer ASN', required: true, min: 1, max: 4294967295},
          {key: 'networks', type: 'list', item: 'cidr', label: 'Accepted networks', addLabel: 'Add network',
            help: 'Prefixes accepted from this peer.'},
        ]},
      ]},
      {key: 'ospf', type: 'group', label: 'OSPF', fields: [
        {key: 'areas', type: 'objects', label: 'Areas', addLabel: 'Add area', fields: [
          {key: 'id', type: 'ip', label: 'Area ID', required: true, help: 'IPv4 area id, such as 0.0.0.0.'},
          {key: 'networks', type: 'list', item: 'cidr', label: 'Networks', addLabel: 'Add network',
            help: 'IPv4 networks in this area.'},
        ]},
      ]},
      {key: 'bfd', type: 'group', label: 'BFD', fields: [
        {key: 'peers', type: 'objects', label: 'Peers', addLabel: 'Add peer', fields: [
          {key: 'address', type: 'ip', label: 'Address', required: true},
        ]},
      ]},
    ],
  },
  {
    id: 'ha',
    title: 'VRRP',
    help: 'One virtual address per interface and VRID. The address must sit inside that interface subnet.',
    fields: [
      {key: 'vrrp', type: 'objects', label: 'Instances', addLabel: 'Add instance', fields: [
        {key: 'interface', type: 'ref', label: 'Interface', required: true, ref: 'interfaces', placeholder: 'Select an interface'},
        {key: 'vrid', type: 'integer', label: 'VRID', required: true, min: 1, max: 255},
        {key: 'priority', type: 'integer', label: 'Priority', required: true, min: 1, max: 255},
        {key: 'virtual_address', type: 'ip', label: 'Virtual address', required: true,
          help: 'Must be inside the chosen interface subnet.'},
      ]},
    ],
  },
  {
    id: 'link_monitor',
    title: 'Link monitors',
    help: 'Probe a target through an interface. The only action this release applies is drop.',
    list: true,
    addLabel: 'Add monitor',
    fields: [
      {key: 'name', type: 'name', label: 'Name', required: true},
      {key: 'interface', type: 'ref', label: 'Interface', required: true, ref: 'interfaces', placeholder: 'Select an interface'},
      {key: 'target', type: 'text', label: 'Target', required: true, help: 'IP address or hostname to probe.'},
      {key: 'proto', type: 'select', label: 'Protocol', required: true, options: ['icmp', 'tcp', 'udp']},
      {key: 'loss_threshold', type: 'integer', label: 'Loss threshold', min: 0, max: 100, help: 'Percent. Empty uses the platform default.'},
      {key: 'action', type: 'select', label: 'Action', options: ['drop'], help: 'drop is the only action applied.'},
    ],
  },
  {
    id: 'monitoring',
    title: 'Monitoring',
    help: 'SNMP and sFlow. The community string is masked.',
    fields: [
      {key: 'snmp', type: 'group', label: 'SNMP', fields: [
        {key: 'community', type: 'text', secret: true, label: 'Community',
          help: 'Masked. Required once any other SNMP field is set.'},
        {key: 'location', type: 'text', label: 'Location', help: 'Free-text location reported by the agent.'},
        {key: 'managers', type: 'list', item: 'ip-or-cidr', label: 'Managers', addLabel: 'Add manager',
          help: 'Manager address or network allowed to query.'},
      ]},
      {key: 'sflow', type: 'group', label: 'sFlow', fields: [
        {key: 'collector', type: 'ip', label: 'Collector', required: true},
        {key: 'port', type: 'integer', label: 'Port', min: 1, max: 65535, help: 'Defaults to 6343 when empty.'},
        {key: 'sampling', type: 'integer', label: 'Sampling', min: 1, max: 65535, help: 'One in N packets. Defaults to 1024 when empty.'},
      ]},
    ],
  },
  {
    id: 'diagnostics',
    title: 'Diagnostics',
    help: 'Capture retention and the TFTP root. Starting a capture is a live action, not part of this document.',
    fields: [
      {key: 'capture', type: 'group', label: 'Capture retention', fields: [
        {key: 'max_files', type: 'integer', label: 'Max files', min: 1, max: 100, help: 'How many capture files to keep.'},
        {key: 'max_bytes', type: 'integer', label: 'Max bytes', min: 1048576, help: 'Smallest accepted value is 1048576 (1 MiB).'},
      ]},
      {key: 'tftp', type: 'group', label: 'TFTP', fields: [
        {key: 'root', type: 'path', label: 'Root', help: 'Absolute path of the directory TFTP serves.'},
      ]},
    ],
  },
  {
    id: 'auth',
    title: 'Authentication',
    help: 'RADIUS for the captive portal. Prefer a secret file so the shared secret is not stored in the revision.',
    fields: [
      {key: 'radius', type: 'group', label: 'RADIUS',
        help: 'Use a secret file. The inline secret is a lab convenience and is stored in cleartext in the committed revision.',
        fields: [
          {key: 'host', type: 'ip-or-host', label: 'Host', required: true, help: 'RADIUS server address or hostname.'},
          {key: 'port', type: 'integer', label: 'Port', min: 1, max: 65535, help: 'Defaults to 1812 when empty.'},
          {key: 'nas_identifier', type: 'text', label: 'NAS identifier', help: 'Name this gateway reports to the server.'},
          {key: 'secret_file', type: 'path', label: 'Secret file',
            help: 'Preferred. Absolute path of a mode 0600 file holding the shared secret.'},
          {key: 'secret', type: 'text', secret: true, label: 'Secret (lab only)',
            help: 'Lab only. Cleartext in the committed revision. Do not set this and a secret file together.'},
        ]},
      {key: 'portal', type: 'group', label: 'Portal',
        help: 'This release accepts 127.0.0.1 only. Leave empty unless you need to pin it.',
        fields: [
          {key: 'listen', type: 'text', label: 'Listen', help: 'Only 127.0.0.1 is accepted.'},
        ]},
    ],
  },
  {
    id: 'logging',
    title: 'Logging',
    help: 'Remote syslog sinks. Flow export is preserved if present; this form does not edit it.',
    fields: [
      {key: 'syslog', type: 'objects', label: 'Syslog sinks', addLabel: 'Add sink', fields: [
        {key: 'host', type: 'ip', label: 'Host', required: true},
        {key: 'port', type: 'integer', label: 'Port', min: 1, max: 65535, help: 'Defaults to 514 when empty.'},
        {key: 'proto', type: 'select', label: 'Protocol', options: ['udp', 'tcp', 'tls'], help: 'Defaults to udp when empty.'},
      ]},
    ],
  },
];

function advisory(field, value) {
  if (field.type === 'checkbox') return '';
  const empty = value === undefined || value === null || value === '';
  if (empty) return field.required ? 'Required.' : '';
  if (field.type === 'integer') {
    if (!Number.isInteger(value)) return 'Enter a whole number.';
    if (field.min !== undefined && value < field.min) return `Must be at least ${field.min}.`;
    if (field.max !== undefined && value > field.max) return `Must be at most ${field.max}.`;
  }
  if (field.type === 'ip' && !isIp(String(value))) return 'Enter an IP address.';
  if (field.type === 'cidr' && !isCidr(String(value))) return 'Enter a network in CIDR form.';
  if (field.type === 'mac' && !MAC_RE.test(String(value))) return 'Enter a MAC address, aa:bb:cc:dd:ee:ff.';
  if (field.type === 'hostname' && !HOST_RE.test(String(value))) return 'Enter a hostname of letters, digits and hyphen.';
  if (field.type === 'name' && !NAME_RE.test(String(value))) return 'Lowercase letters, digits, hyphen or underscore, up to 31 characters.';
  if (field.type === 'ip-or-host' && !isIp(String(value)) && !HOST_RE.test(String(value))) return 'Enter an IP address or hostname.';
  if (field.type === 'ip-or-cidr' && !isIp(String(value)) && !isCidr(String(value))) return 'Enter an IP address or a network in CIDR form.';
  if (field.type === 'path' && (typeof value !== 'string' || !value.startsWith('/'))) return 'Enter an absolute path.';
  return '';
}

window.OegModel = {
  NAME_RE, HOST_RE, MAC_RE, isIp, isCidr,
  emptyDocument, loadDocument, serialize, sectionSpecs, advisory,
};
