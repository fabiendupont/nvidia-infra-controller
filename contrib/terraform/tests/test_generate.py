# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the Terraform provider generator backend."""

import os

import pytest

from common import load_spec, camel_to_snake, detect_nested_resource_key
from backends.terraform import (
    analyze_field,
    generate,
    go_path_params,
    safe_format,
    safe_tf_name,
    snake_to_pascal,
    tag_to_resource_name,
)
from backends.terraform_config import SKIP_PATHS, SKIP_TAGS, TAG_TO_RESOURCE


class TestNameHelpers:
    def test_snake_to_pascal(self):
        assert snake_to_pascal('vpc_peering') == 'VpcPeering'

    def test_tag_to_resource_name_mapped(self):
        assert tag_to_resource_name('SSH Key Group') == 'ssh_key_group'

    def test_tag_to_resource_name_default(self):
        assert tag_to_resource_name('Allocation Constraint') == 'allocation_constraint'

    def test_safe_tf_name_reserved(self):
        assert safe_tf_name('count') == 'count_value'

    def test_safe_tf_name_plain(self):
        assert safe_tf_name('name') == 'name'


class TestSafeFormat:
    def test_template_brace_escapes_resolve(self):
        assert safe_format('func f() {{ return 0 }}', x=1) == 'func f() { return 0 }'

    def test_placeholder_substitution(self):
        assert safe_format('type {rp}Resource struct {{}}', rp='Vpc') == 'type VpcResource struct {}'

    def test_substituted_go_braces_survive_verbatim(self):
        # Regression: nested Go type expressions like AttrTypes()}} must not
        # be collapsed by the template's }} unescaping.
        value = 'types.ListType{ElemType: types.ObjectType{AttrTypes: XAttrTypes()}}'
        assert safe_format('{expr},', expr=value) == value + ','

    def test_placeholder_and_escape_adjacent(self):
        assert safe_format('&{rp}Resource{{}}', rp='Vpc') == '&VpcResource{}'


class TestAnalyzeField:
    def test_string(self):
        f = analyze_field('name', {'type': 'string'}, {}, 'Vpc', ['name'])
        assert f['go_type'] == 'types.String'
        assert f['tf_attr_type'] == 'string'
        assert f['required'] is True

    def test_integer(self):
        f = analyze_field('port', {'type': 'integer'}, {}, 'Vpc', [])
        assert f['go_type'] == 'types.Int64'
        assert f['tf_attr_type'] == 'int64'

    def test_string_map(self):
        f = analyze_field('labels', {'type': 'object', 'additionalProperties': {'type': 'string'}}, {}, 'Vpc', [])
        assert f['tf_attr_type'] == 'map_string'

    def test_nested_object(self):
        schema = {'type': 'object', 'properties': {'name': {'type': 'string'}}}
        f = analyze_field('spec', schema, {}, 'Vpc', [])
        assert f['tf_attr_type'] == 'single_nested'
        assert f['nested_type_name'] == 'VpcSpec'
        assert [sf['snake_name'] for sf in f['sub_fields']] == ['name']

    def test_list_of_objects(self):
        schema = {'type': 'array', 'items': {'type': 'object', 'properties': {'id': {'type': 'string'}}}}
        f = analyze_field('items', schema, {}, 'Vpc', [])
        assert f['tf_attr_type'] == 'list_nested'
        assert f['nested_type_name'] == 'VpcItemsItem'

    def test_read_only_flag(self):
        f = analyze_field('created', {'type': 'string', 'readOnly': True}, {}, 'Vpc', [])
        assert f['read_only'] is True


class TestGoPathParams:
    def test_org_excluded(self):
        info = {'id_param': 'id'}
        assert go_path_params('/v2/org/{org}/nico/vpc/{vpcId}', info) == \
            'map[string]string{"vpcId": data.VpcId.ValueString()}'

    def test_id_param_uses_id(self):
        info = {'id_param': 'id'}
        assert go_path_params('/v2/org/{org}/nico/vpc/{id}', info) == \
            'map[string]string{"id": data.Id.ValueString()}'

    def test_empty(self):
        assert go_path_params('', {'id_param': 'id'}) == 'map[string]string{}'


def _obj(props, required=None):
    schema = {'type': 'object', 'properties': props}
    if required is not None:
        schema['required'] = required
    return schema


def _resp(tags, schema):
    return {
        'tags': tags,
        'responses': {'200': {'content': {'application/json': {'schema': schema}}}},
    }


def _spec():
    """Minimal spec with one writable+readable resource and one read-only tag."""
    vpc_item = _obj({
        'id': {'type': 'string', 'readOnly': True},
        'name': {'type': 'string'},
    })
    return {
        'info': {'version': '2.9.0'},
        'tags': [
            {'name': 'VPC', 'description': 'Virtual private clouds.'},
            {'name': 'Audit', 'description': 'Audit records.'},
        ],
        'paths': {
            '/v2/org/{org}/nico/vpc': {
                'get': _resp(['VPC'], {'type': 'array', 'items': vpc_item}),
                'post': {
                    'tags': ['VPC'],
                    'requestBody': {'content': {'application/json': {'schema': _obj(
                        {'name': {'type': 'string'}}, required=['name'],
                    )}}},
                    'responses': {'201': {'content': {'application/json': {'schema': _obj(
                        {'id': {'type': 'string'}},
                    )}}}},
                },
            },
            '/v2/org/{org}/nico/vpc/{id}': {
                'get': {
                    'tags': ['VPC'],
                    'responses': {'200': {'content': {'application/json': {'schema': vpc_item}}}},
                },
                'delete': {'tags': ['VPC'], 'responses': {'204': {}}},
            },
            '/v2/org/{org}/nico/audit': {
                'get': _resp(['Audit'], {'type': 'array', 'items': _obj({'id': {'type': 'string'}})}),
            },
            # Unscoped writable resource: exercises the passthrough
            # ImportState (no `strings` import).
            '/v2/org/{org}/nico/rule': {
                'get': _resp(['Rule'], {'type': 'array', 'items': _obj({'id': {'type': 'string'}})}),
                'post': {
                    'tags': ['Rule'],
                    'requestBody': {'content': {'application/json': {'schema': _obj(
                        {'name': {'type': 'string'}}, required=['name'],
                    )}}},
                    'responses': {'201': {'content': {'application/json': {'schema': _obj(
                        {'id': {'type': 'string'}},
                    )}}}},
                },
            },
            # Skipped path must not produce any provider surface.
            '/v2/org/{org}/nico/vpc/{vpcId}/virtualization': {
                'patch': {'tags': ['VPC'], 'responses': {'204': {}}},
            },
        },
    }


class TestGenerate:
    def _run(self, tmp_path, spec=None):
        root = str(tmp_path)
        out = os.path.join(root, 'tf-out')
        generated = generate(spec or _spec(), out)
        return root, out, generated

    def test_generates_resource_and_datasource_files(self, tmp_path):
        root, out, generated = self._run(tmp_path)
        assert generated == sorted(generated)
        assert 'resource_vpc.go' in generated
        assert 'data_source_vpc.go' in generated
        assert 'data_source_audit.go' in generated
        assert 'resources_registry.go' in generated

    def test_read_only_tag_yields_data_source_only(self, tmp_path):
        root, out, generated = self._run(tmp_path)
        assert not os.path.exists(os.path.join(out, 'resource_audit.go'))

    def test_skipped_paths_produce_no_files(self, tmp_path):
        root, out, generated = self._run(tmp_path)
        assert not any('virtualization' in g for g in generated)

    def test_stale_generated_files_removed(self, tmp_path):
        root, out, generated = self._run(tmp_path)
        stale = os.path.join(out, 'resource_gone.go')
        with open(stale, 'w') as f:
            f.write('// stale')
        self._run(tmp_path)
        assert not os.path.exists(stale)

    def test_dry_run_writes_nothing(self, tmp_path, capsys):
        out = str(tmp_path / 'tf-out')
        # root is passed to prove the backend tolerates it (the CLI always
        # sends it), even though the Terraform backend ignores it.
        generate(_spec(), out, root=str(tmp_path), dry_run=True)
        assert not os.path.exists(out)
        assert 'resource_vpc.go' in capsys.readouterr().out

    def test_resource_file_imports_trimmed(self, tmp_path):
        """Unused imports are omitted, and scoped resources keep theirs.

        vpc is a scoped resource (scope_fields in RESOURCE_OVERRIDES), so its
        composite-ID ImportState needs `strings`; rule is unscoped and must
        not import it. Neither has nested attributes, so neither imports
        `attr` or `basetypes`.
        """
        root, out, generated = self._run(tmp_path)
        with open(os.path.join(out, 'resource_vpc.go')) as f:
            vpc_code = f.read()
        with open(os.path.join(out, 'resource_rule.go')) as f:
            rule_code = f.read()
        assert '"strings"' in vpc_code
        assert '"strings"' not in rule_code
        for code in (vpc_code, rule_code):
            assert '"github.com/hashicorp/terraform-plugin-framework/attr"' not in code
            assert '"github.com/hashicorp/terraform-plugin-framework/types/basetypes"' not in code

    def test_registry_references_all_types(self, tmp_path):
        root, out, generated = self._run(tmp_path)
        with open(os.path.join(out, 'resources_registry.go')) as f:
            code = f.read()
        assert 'NewVpcResource,' in code
        assert 'NewAuditDataSource,' in code
        assert 'NewVpcDataSource,' in code


class TestSkipPathsCurrentSpec:
    def test_skip_paths_exist_in_spec(self):
        """Every configured skip path must match a real spec path.

        The API namespace moved from ``carbide`` to ``nico`` after the first
        Terraform backend was written, silently turning every skip into a
        no-op; this pins the list to the current spec so a future rename or
        removal fails here instead of leaking endpoints into the provider.
        """
        spec = load_spec(_spec_path())
        paths = set(spec['paths'])
        stale = sorted(p for p in SKIP_PATHS if p not in paths)
        assert stale == []


def _spec_path():
    return os.path.join(
        os.path.dirname(os.path.abspath(__file__)), '..', '..', '..',
        'rest-api', 'openapi', 'spec.yaml',
    )


def _expected_surface_names(spec):
    """Derive the expected provider surface from the raw spec, independently
    of the generator's grouping and CRUD analysis.

    For every non-skipped path operation, resolve its resource name from the
    tag (and nested-path key) and collect the names. The generator must
    produce at least one file per name, and no file for anything else.
    """
    names = set()
    for path, path_item in spec['paths'].items():
        if path in SKIP_PATHS:
            continue
        for method in ('get', 'post', 'patch', 'put', 'delete'):
            operation = path_item.get(method)
            if not operation:
                continue
            tags = operation.get('tags', [])
            if not tags or tags[0] in SKIP_TAGS:
                continue
            tag = tags[0]
            name = TAG_TO_RESOURCE.get(tag, camel_to_snake(tag.replace(' ', '')))
            nested = detect_nested_resource_key(path)
            if nested and nested != name:
                name = nested
            names.add(name)
    return names


class TestFullSpecCoverage:
    def test_generated_files_cover_the_spec(self, tmp_path):
        """Every spec entry the policy admits must yield a provider file.

        This is the accuracy gate for the Terraform backend: nothing
        generated is committed, so nothing can go stale — the failure mode
        to guard against is the generator (or its skip policy) silently
        failing to cover the spec, which no regenerate-and-compare check
        can see because both sides come from the same generator.
        """
        spec = load_spec(_spec_path())
        out = str(tmp_path / 'provider')
        generated = generate(spec, out)

        expected = _expected_surface_names(spec)
        got = set()
        for g in generated:
            if g == 'resources_registry.go':
                continue
            assert g.startswith(('resource_', 'data_source_')), g
            got.add(g[len('resource_'):-3] if g.startswith('resource_') else g[len('data_source_'):-3])

        missing = sorted(expected - got)
        leaked = sorted(got - expected)
        assert missing == [], 'spec entries with no generated file: %s' % missing
        assert leaked == [], 'generated files with no spec entry: %s' % leaked

    def test_generation_is_deterministic(self, tmp_path):
        """Two generation runs must produce byte-identical output.

        The publish workflow syncs what CI validated; any nondeterminism
        (ordering, timestamps) would make that comparison meaningless.
        """
        spec = load_spec(_spec_path())
        out1 = str(tmp_path / 'run1')
        out2 = str(tmp_path / 'run2')
        files1 = generate(spec, out1)
        files2 = generate(spec, out2)
        assert files1 == files2
        for name in files1:
            with open(os.path.join(out1, name)) as f1, open(os.path.join(out2, name)) as f2:
                assert f1.read() == f2.read(), name
