# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the nvidia.infra_controller.nico inventory plugin.

The plugin is loaded through ansible's plugin loader against a real
collection tree (a symlink to ansible/), because option defaults and the
constructed/inventory_cache doc fragments only resolve for a loader-visible
collection plugin. The conftest sys.modules aliases for module_utils are
dropped first so the real collection packages resolve instead.
"""

import os
import sys
import tempfile

import pytest

for _name in [n for n in list(sys.modules) if n.startswith('ansible_collections')]:
    del sys.modules[_name]

_COLLECTIONS_ROOT = tempfile.mkdtemp(prefix='nico-inventory-tests-')
_COLLECTION_DST = os.path.join(_COLLECTIONS_ROOT, 'ansible_collections', 'nvidia', 'infra_controller')
os.makedirs(os.path.dirname(_COLLECTION_DST))
os.symlink(os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..')), _COLLECTION_DST)
os.environ.setdefault('ANSIBLE_COLLECTIONS_PATH', _COLLECTIONS_ROOT)

from ansible.plugins.loader import init_plugin_loader, inventory_loader  # noqa: E402

init_plugin_loader()

import ansible_collections.nvidia.infra_controller.plugins.inventory.nico as nico  # noqa: E402
from ansible_collections.nvidia.infra_controller.plugins.inventory.nico import (  # noqa: E402
    InventoryModule,
    build_instance_query,
    default_group_names,
    select_address,
    shape_hostvars,
)


def convert_keys_expected(instance):
    """snake_case keys of an instance, for the no-derived-variables test."""
    from ansible_collections.nvidia.infra_controller.plugins.module_utils.common import convert_keys, camel_to_snake

    return convert_keys(instance, camel_to_snake)


def _instance(**overrides):
    """A minimal Instance payload in the API's camelCase shape."""
    instance = {
        'id': 'inst-1',
        'name': 'gpu-node-1',
        'tenantId': 'tenant-a',
        'siteId': 'site-a',
        'instanceTypeId': 'type-dgx',
        'vpcId': 'vpc-a',
        'machineId': 'machine-1',
        'status': 'Ready',
        'labels': {'env': 'prod'},
        'interfaces': [
            {
                'device': 'data-0',
                'macAddress': '52:54:00:16:04:83',
                'isPhysical': True,
                'ipAddresses': ['192.0.2.10', 'fd00::10'],
                'subnetId': 'subnet-a',
            },
            {
                'device': 'data-1',
                'macAddress': '52:54:00:16:04:84',
                'isPhysical': False,
                'ipAddresses': ['198.51.100.20'],
                'subnetId': 'subnet-b',
            },
        ],
    }
    instance.update(overrides)
    return instance


class TestBuildInstanceQuery:
    def test_empty_filters(self):
        assert build_instance_query({}) == {}

    def test_none_and_empty_values_dropped(self):
        assert build_instance_query({'site_ids': None, 'statuses': []}) == {}

    def test_list_values_passed_through(self):
        params = build_instance_query({'site_ids': ['site-a', 'site-b'], 'statuses': ['Ready']})
        assert params == {'siteId': ['site-a', 'site-b'], 'status': ['Ready']}

    def test_single_value_normalized_to_list(self):
        assert build_instance_query({'vpc_ids': 'vpc-a'}) == {'vpcId': ['vpc-a']}

    def test_query_string_included(self):
        assert build_instance_query({'query': 'dgx'}) == {'query': 'dgx'}

    def test_keys_are_camelcase_api_fields(self):
        # Required for NicoClient's client-side filtering behind the proxy.
        assert 'siteId' in build_instance_query({'site_ids': ['x']})
        assert 'networkSecurityGroupId' in build_instance_query({'network_security_group_ids': ['x']})


class TestShapeHostvars:
    def test_keys_converted_to_snake_case(self):
        hostvars = shape_hostvars(_instance())
        assert hostvars['site_id'] == 'site-a'
        assert hostvars['machine_id'] == 'machine-1'
        assert hostvars['instance_type_id'] == 'type-dgx'

    def test_labels_keys_preserved(self):
        hostvars = shape_hostvars(_instance())
        assert hostvars['labels'] == {'env': 'prod'}

    def test_interfaces_available(self):
        hostvars = shape_hostvars(_instance())
        assert hostvars['interfaces'][0]['mac_address'] == '52:54:00:16:04:83'
        assert hostvars['interfaces'][0]['is_physical'] is True

    def test_no_derived_variables(self):
        # The plugin exposes the API payload only; consumers define their own
        # mappings with compose rather than the plugin deriving them.
        hostvars = shape_hostvars(_instance())
        assert set(hostvars) == set(convert_keys_expected(_instance()))

    def test_machine_nested_when_present(self):
        machine = {'id': 'machine-1', 'productName': 'DGX B300', 'serialNumber': 'SN123'}
        hostvars = shape_hostvars(_instance(), machine)
        assert hostvars['machine']['product_name'] == 'DGX B300'
        assert hostvars['machine']['serial_number'] == 'SN123'

    def test_machine_absent_when_not_requested(self):
        assert 'machine' not in shape_hostvars(_instance())


class TestSelectAddress:
    def test_prefers_physical_interface_ipv4(self):
        assert select_address(_instance()) == '192.0.2.10'

    def test_ipv6_family_selected(self):
        assert select_address(_instance(), 'ipv6') == 'fd00::10'

    def test_no_addresses_returns_none(self):
        assert select_address(_instance(interfaces=[])) is None

    def test_missing_family_returns_none(self):
        instance = _instance(interfaces=[{'isPhysical': True, 'ipAddresses': ['fd00::10']}])
        assert select_address(instance, 'ipv4') is None

    def test_virtual_interface_used_when_physical_has_no_ip(self):
        instance = _instance(interfaces=[
            {'device': 'data-0', 'isPhysical': True, 'ipAddresses': []},
            {'device': 'data-1', 'isPhysical': False, 'ipAddresses': ['203.0.113.5']},
        ])
        assert select_address(instance) == '203.0.113.5'


class TestDefaultGroupNames:
    def test_all_groups(self):
        assert default_group_names(_instance()) == [
            'nico_site_site-a',
            'nico_tenant_tenant-a',
            'nico_instance_type_type-dgx',
            'nico_status_Ready',
        ]

    def test_null_fields_skipped(self):
        instance = _instance(instanceTypeId=None, status=None)
        assert default_group_names(instance) == ['nico_site_site-a', 'nico_tenant_tenant-a']


class _FakeClient(object):
    """Stands in for NicoClient: records calls, returns canned payloads."""

    instances = []
    machines = {}
    list_params = None

    def __init__(self, module):
        self.params = module.params

    def list_all(self, path, params=None):
        _FakeClient.list_params = params
        return list(_FakeClient.instances)

    def get(self, path):
        for machine_id, machine in _FakeClient.machines.items():
            if path.endswith('/machine/%s' % machine_id):
                return machine
        return None


class TestParse:
    @staticmethod
    def _write_source(tmp_path, extra_config=''):
        path = tmp_path / 'nico.yml'
        path.write_text(
            'plugin: nvidia.infra_controller.nico\n'
            'api_url: https://api.nico.example\n'
            'api_token: token\n'
            'org: my-org\n' + extra_config
        )
        return str(path)

    @pytest.fixture
    def parsed(self, tmp_path, monkeypatch):
        def _parse(instances, machines=None, extra_config=''):
            _FakeClient.instances = instances
            _FakeClient.machines = machines or {}
            _FakeClient.list_params = None
            monkeypatch.setattr(nico, 'NicoClient', _FakeClient)

            from ansible.inventory.data import InventoryData
            from ansible.parsing.dataloader import DataLoader

            source = self._write_source(tmp_path, extra_config)
            inventory = InventoryData()
            plugin = inventory_loader.get('nvidia.infra_controller.nico')
            assert plugin is not None
            plugin.parse(inventory, DataLoader(), source)
            return inventory

        return _parse

    def test_hosts_and_hostvars(self, parsed):
        inventory = parsed([_instance()])
        host = inventory.get_host('gpu-node-1')
        assert host is not None
        assert host.vars['site_id'] == 'site-a'
        assert host.vars['interfaces'][0]['mac_address'] == '52:54:00:16:04:83'
        assert host.vars['ansible_host'] == '192.0.2.10'

    def test_compose_builds_device_to_mac_mapping(self, parsed):
        # Downstream consumers own their mappings; the plugin only exposes
        # interfaces. This is the recipe a consumer uses to map logical
        # device names to MAC addresses. Compose values are bare Jinja
        # expressions: ansible-core 2.19+ rejects {{ }} delimiters here.
        inventory = parsed(
            [_instance()],
            extra_config=(
                'compose:\n'
                "  interface_macs: interfaces | selectattr('mac_address', 'defined')"
                " | selectattr('device', 'defined')"
                " | items2dict(key_name='device', value_name='mac_address')\n"
            ),
        )
        host = inventory.get_host('gpu-node-1')
        assert host.vars['interface_macs'] == {
            'data-0': '52:54:00:16:04:83',
            'data-1': '52:54:00:16:04:84',
        }

    def test_host_name_falls_back_to_id(self, parsed):
        inventory = parsed([_instance(name=None)])
        assert inventory.get_host('inst-1') is not None

    def test_host_name_option_uses_id(self, parsed):
        inventory = parsed([_instance()], extra_config='host_name: id\n')
        assert inventory.get_host('inst-1') is not None

    def test_default_groups_created(self, parsed):
        inventory = parsed([_instance()])
        assert 'nico_site_site_a' in inventory.groups
        assert 'nico_tenant_tenant_a' in inventory.groups
        assert 'gpu-node-1' in [h.name for h in inventory.groups['nico_status_ready'].hosts]

    def test_status_filter_default_is_ready(self, parsed):
        # The documented default (['Ready']) must reach the API as a filter.
        parsed([_instance()])
        assert _FakeClient.list_params.get('status') == ['Ready']

    def test_empty_statuses_disables_filter(self, parsed):
        parsed([_instance()], extra_config='statuses: []\n')
        assert 'status' not in (_FakeClient.list_params or {})

    def test_site_filter_forwarded(self, parsed):
        parsed([_instance()], extra_config='site_ids:\n  - site-a\n')
        assert _FakeClient.list_params.get('siteId') == ['site-a']

    def test_ansible_host_unset_without_addresses(self, parsed):
        inventory = parsed([_instance(interfaces=[])])
        assert 'ansible_host' not in inventory.get_host('gpu-node-1').vars

    def test_compose_overrides_ansible_host(self, parsed):
        inventory = parsed(
            [_instance()],
            extra_config='compose:\n  ansible_host: interfaces[1].ip_addresses[0]\n',
        )
        assert inventory.get_host('gpu-node-1').vars['ansible_host'] == '198.51.100.20'

    def test_keyed_groups(self, parsed):
        inventory = parsed(
            [_instance()],
            extra_config='keyed_groups:\n  - key: site_id\n    prefix: nico_zone\n',
        )
        assert 'gpu-node-1' in [h.name for h in inventory.groups['nico_zone_site_a'].hosts]

    def test_composed_groups(self, parsed):
        inventory = parsed(
            [_instance()],
            extra_config='groups:\n  gpu_hosts: machine_id is not none\n',
        )
        assert 'gpu-node-1' in [h.name for h in inventory.groups['gpu_hosts'].hosts]

    def test_machine_fetched_when_included(self, parsed):
        machine = {'id': 'machine-1', 'productName': 'DGX B300'}
        inventory = parsed(
            [_instance()],
            machines={'machine-1': machine},
            extra_config='include_machine_facts: true\n',
        )
        host = inventory.get_host('gpu-node-1')
        assert host.vars['machine']['product_name'] == 'DGX B300'

    def test_machine_not_fetched_by_default(self, parsed):
        inventory = parsed([_instance()], machines={'machine-1': {'id': 'machine-1'}})
        assert 'machine' not in inventory.get_host('gpu-node-1').vars

    def test_verify_file_requires_plugin_key(self, tmp_path):
        plugin = inventory_loader.get('nvidia.infra_controller.nico')
        yes = tmp_path / 'yes.yml'
        yes.write_text('plugin: nvidia.infra_controller.nico\n')
        no = tmp_path / 'no.yml'
        no.write_text('plugin: something.else\n')
        assert plugin.verify_file(str(yes)) is True
        assert plugin.verify_file(str(no)) is False
