#!/usr/bin/python
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import absolute_import, division, print_function
__metaclass__ = type

DOCUMENTATION = r'''
    name: nico
    author:
      - NVIDIA CORPORATION (@nvidia)
    short_description: NICo bare-metal instance inventory source
    description:
      - Fetches instances from the NVIDIA Infra Controller (NICo) REST API and exposes them as inventory hosts.
      - Each instance becomes a host whose variables are the instance fields converted to snake_case
        (for example C(siteId) becomes C(site_id), C(machineId) becomes C(machine_id)).
      - Every network interface is available under C(interfaces), with C(mac_address), C(ip_addresses),
        C(device), C(subnet_id), and C(is_physical) fields.
      - Supports the standard constructed-inventory options (O(compose), O(groups),
        O(keyed_groups)) for custom variable mappings and grouping, plus API-side
        filtering through O(site_ids), O(vpc_ids), O(instance_type_ids), O(statuses),
        and O(query).
    version_added: 1.0.0
    options:
      plugin:
        description: token that ensures this is a source file for the nvidia.infra_controller.nico plugin.
        required: true
        choices:
          - nvidia.infra_controller.nico
          - nico
      api_url:
        description:
          - Base URL of the NICo REST API.
          - Can also be set via the C(NVIDIA_NICO_API_URL) environment variable.
        type: str
        required: true
        env:
          - name: NVIDIA_NICO_API_URL
      api_token:
        description:
          - Bearer token for authentication. Treated as a secret and never logged or cached.
          - Can also be set via the C(NVIDIA_NICO_API_TOKEN) environment variable.
        type: str
        required: true
        env:
          - name: NVIDIA_NICO_API_TOKEN
      org:
        description:
          - Organization name.
          - Can also be set via the C(NVIDIA_NICO_ORG) environment variable.
        type: str
        required: true
        env:
          - name: NVIDIA_NICO_ORG
      api_path_prefix:
        description:
          - API path prefix used when the REST API is reached through a site proxy.
          - Can also be set via the C(NVIDIA_NICO_API_PATH_PREFIX) environment variable.
        type: str
        default: nico
        env:
          - name: NVIDIA_NICO_API_PATH_PREFIX
      site_ids:
        description: Restrict inventory to instances in these NICo Sites.
        type: list
        elements: str
      vpc_ids:
        description: Restrict inventory to instances attached to these VPCs.
        type: list
        elements: str
      instance_type_ids:
        description: Restrict inventory to instances of these instance types.
        type: list
        elements: str
      operating_system_ids:
        description: Restrict inventory to instances with these operating systems installed.
        type: list
        elements: str
      network_security_group_ids:
        description: Restrict inventory to instances in these Network Security Groups.
        type: list
        elements: str
      statuses:
        description:
          - Restrict inventory to instances in these statuses.
          - Defaults to V(Ready) so that only instances with a provisioned network are returned.
          - Set to an empty list to include every status.
        type: list
        elements: str
        default:
          - Ready
      query:
        description: Free-text search applied server-side across name, description, status, and labels.
        type: str
      address_family:
        description:
          - IP family used to pick the default C(ansible_host) from the instance's interfaces.
          - The first matching address of the requested family wins, preferring physical interfaces.
          - Override entirely with O(compose); for example, map C(ansible_host) from a specific entry of C(interfaces).
        type: str
        choices:
          - ipv4
          - ipv6
        default: ipv4
      host_name:
        description:
          - Instance field used as the inventory host name. Falls back to the instance ID when
            the chosen field is empty.
        type: str
        choices:
          - name
          - id
        default: name
      include_machine_facts:
        description:
          - Fetch the physical Machine record for each instance and expose it under the C(machine)
            host variable (health, vendor, product name, serial number, and related hardware facts).
          - Requires one additional API request per instance; disabled by default.
        type: bool
        default: false
    extends_documentation_fragment:
      - ansible.builtin.constructed
      - ansible.builtin.inventory_cache
'''

EXAMPLES = r'''
# Minimal source: auth via environment variables
# (NVIDIA_NICO_API_URL, NVIDIA_NICO_API_TOKEN, NVIDIA_NICO_ORG)
plugin: nvidia.infra_controller.nico

# Explicit auth and API-side scoping
plugin: nvidia.infra_controller.nico
api_url: https://api.nico.nvidia.com
api_token: "{{ lookup('env', 'NVIDIA_NICO_API_TOKEN') }}"
org: my-org
site_ids:
  - 550e8400-e29b-41d4-a716-446655440000
statuses:
  - Ready

# Custom variable mapping, grouping, and selection
plugin: nvidia.infra_controller.nico
compose:
  ansible_host: interfaces[0].ip_addresses[0]
  nico_region: site_id
keyed_groups:
  - key: site_id
    prefix: nico_site
  - key: status
    prefix: nico_state
groups:
  gpu_hosts: machine_id is not none
strict: false
'''

import yaml

from ansible.errors import AnsibleError, AnsibleParserError
from ansible.module_utils.common.text.converters import to_native
from ansible.plugins.inventory import BaseInventoryPlugin, Constructable, Cacheable

from ansible_collections.nvidia.infra_controller.plugins.module_utils.client import NicoClient
from ansible_collections.nvidia.infra_controller.plugins.module_utils.common import camel_to_snake, convert_keys

# REST paths. ``{org}`` is resolved by NicoClient; ``{machineId}`` by the caller.
INSTANCE_LIST_PATH = '/v2/org/{org}/nico/instance'
MACHINE_ITEM_PATH = '/v2/org/{org}/nico/machine/{machineId}'

# Inventory options that translate into list-instance query parameters. Values
# must stay camelCase to match the API field names: NicoClient applies the
# same keys as client-side filters when running behind the site proxy, where
# query parameters cannot be forwarded.
OPTION_TO_QUERY = {
    'site_ids': 'siteId',
    'vpc_ids': 'vpcId',
    'instance_type_ids': 'instanceTypeId',
    'operating_system_ids': 'operatingSystemId',
    'network_security_group_ids': 'networkSecurityGroupId',
    'statuses': 'status',
}


class _OptionsAdapter(object):
    """Minimal AnsibleModule stand-in so NicoClient can serve inventory.

    Inventory plugins have no AnsibleModule; NicoClient only needs the option
    dict and an error path. fail_json normally exits the process, which would
    kill the inventory parse loop, so it raises AnsibleError instead.
    """

    def __init__(self, options):
        self.params = options

    def fail_json(self, **kwargs):
        raise AnsibleError(to_native(kwargs.get('msg', 'NICo API client error')))


def build_instance_query(filters):
    """Translate inventory filter options into list-instance query parameters.

    ``filters`` maps option names (site_ids, ...) to their configured values.
    Empty and absent filters are dropped; single values are normalized to
    one-element lists because the API takes repeated query parameters.
    """
    params = {}
    for option, api_name in sorted(OPTION_TO_QUERY.items()):
        value = filters.get(option)
        if not value:
            continue
        values = value if isinstance(value, (list, tuple)) else [value]
        params[api_name] = [str(v) for v in values]
    query = filters.get('query')
    if query:
        params['query'] = str(query)
    return params


def shape_hostvars(instance, machine=None):
    """Convert an Instance payload into snake_case inventory host variables.

    Adds the ``machine`` nesting when a Machine payload is given. Everything
    else is the instance as the API returns it, converted to snake_case, so
    downstream consumers define their own mappings with O(compose).
    """
    hostvars = convert_keys(instance, camel_to_snake)
    if machine:
        hostvars['machine'] = convert_keys(machine, camel_to_snake)
    return hostvars


def select_address(instance, address_family='ipv4'):
    """Pick the default ansible_host address for an instance.

    Scans interfaces in order, physical first, and returns the first IP of
    the requested family. Returns None when the instance has no matching
    address, leaving ansible_host unset.
    """
    want_ipv6 = address_family == 'ipv6'
    interfaces = list(instance.get('interfaces') or [])
    interfaces.sort(key=lambda i: not i.get('isPhysical', False))
    for interface in interfaces:
        for address in interface.get('ipAddresses') or []:
            is_ipv6 = ':' in address
            if is_ipv6 == want_ipv6:
                return address
    return None


def default_group_names(instance):
    """Return the site, tenant, instance type, and status group names.

    Groups use the ``nico_`` prefix so user-defined groups cannot collide.
    Fields that are absent or null are skipped. The names are sanitized to
    valid group characters (lowercase alphanumeric and underscore) by the
    caller, since statuses carry capitals and IDs carry dashes.
    """
    groups = []
    site_id = instance.get('siteId')
    tenant_id = instance.get('tenantId')
    instance_type_id = instance.get('instanceTypeId')
    status = instance.get('status')
    if site_id:
        groups.append('nico_site_%s' % site_id)
    if tenant_id:
        groups.append('nico_tenant_%s' % tenant_id)
    if instance_type_id:
        groups.append('nico_instance_type_%s' % instance_type_id)
    if status:
        groups.append('nico_status_%s' % status)
    return groups


class InventoryModule(BaseInventoryPlugin, Constructable, Cacheable):
    """Dynamic inventory source for NICo instances."""

    NAME = 'nvidia.infra_controller.nico'

    def verify_file(self, path):
        """Accept readable YAML files whose plugin key names this plugin.

        The content check matters more than the extension check: the base
        implementation accepts any readable file, which would let this plugin
        claim unrelated YAML inventory sources.
        """
        if not super(InventoryModule, self).verify_file(path):
            return False
        try:
            with open(path, 'rb') as config_file:
                config = yaml.safe_load(config_file)
            return isinstance(config, dict) and config.get('plugin') in (self.NAME, 'nico')
        except (OSError, yaml.YAMLError):
            return False

    def parse(self, inventory, loader, path, cache=True):
        super(InventoryModule, self).parse(inventory, loader, path)
        self._read_config_data(path=path)

        try:
            self.load_cache_plugin()
        except Exception as e:
            raise AnsibleParserError('Unable to load the inventory cache plugin: %s' % to_native(e))

        cache_key = self.get_cache_key(path)
        use_cache = cache and self.get_option('cache')

        instances = None
        machines = {}
        if use_cache:
            try:
                cached = self.cache.get(cache_key)
            except Exception as e:  # pylint: disable=broad-except
                self.display.warning('Could not read inventory cache: %s' % to_native(e))
                cached = None
            if isinstance(cached, dict):
                instances = cached.get('instances')
                machines = cached.get('machines') or {}

        if instances is None:
            instances, machines = self._fetch()
            if use_cache:
                self.cache[cache_key] = {'instances': instances, 'machines': machines}
                self.update_cache_if_changed()

        self._populate(instances, machines)

    def _make_client(self):
        options = dict(
            api_url=self.get_option('api_url'),
            api_token=self.get_option('api_token'),
            org=self.get_option('org'),
            api_path_prefix=self.get_option('api_path_prefix'),
        )
        return NicoClient(_OptionsAdapter(options))

    def _fetch(self):
        """Fetch instances (and optionally machines) from the NICo API."""
        client = self._make_client()
        filters = dict(
            site_ids=self.get_option('site_ids'),
            vpc_ids=self.get_option('vpc_ids'),
            instance_type_ids=self.get_option('instance_type_ids'),
            operating_system_ids=self.get_option('operating_system_ids'),
            network_security_group_ids=self.get_option('network_security_group_ids'),
            statuses=self.get_option('statuses'),
            query=self.get_option('query'),
        )
        instances = client.list_all(INSTANCE_LIST_PATH, params=build_instance_query(filters)) or []

        machines = {}
        if self.get_option('include_machine_facts'):
            for instance in instances:
                machine_id = instance.get('machineId')
                if machine_id and machine_id not in machines:
                    # NicoClient resolves {org} itself; only the machine ID is
                    # substituted here.
                    machines[machine_id] = client.get(MACHINE_ITEM_PATH.replace('{machineId}', machine_id)) or {}
        return instances, machines

    def _populate(self, instances, machines):
        """Add hosts, host variables, default groups, and constructed groups."""
        address_family = self.get_option('address_family')
        host_name = self.get_option('host_name')
        strict = self.get_option('strict')
        compose = self.get_option('compose')
        composed_groups = self.get_option('groups')
        keyed_groups = self.get_option('keyed_groups')

        for instance in instances:
            hostvars = shape_hostvars(instance, machines.get(instance.get('machineId')))
            hostname = None
            if host_name == 'name':
                hostname = instance.get('name')
            hostname = hostname or instance.get('id')
            if not hostname:
                continue
            host = self.inventory.add_host(hostname)
            for key, value in hostvars.items():
                self.inventory.set_variable(host, key, value)
            address = select_address(instance, address_family)
            if address:
                self.inventory.set_variable(host, 'ansible_host', address)
            for group in default_group_names(instance):
                # Group names must be lowercase alphanumeric/underscore:
                # statuses carry capitals and UUIDs carry dashes.
                group = self._sanitize_group_name(group).lower()
                self.inventory.add_group(group)
                self.inventory.add_child(group, host)
            # Constructed features run last so O(compose) can override the
            # default ansible_host and the default groups.
            self._set_composite_vars(compose, hostvars, host, strict=strict)
            self._add_host_to_composed_groups(composed_groups, hostvars, host, strict=strict)
            self._add_host_to_keyed_groups(keyed_groups, hostvars, host, strict=strict)
