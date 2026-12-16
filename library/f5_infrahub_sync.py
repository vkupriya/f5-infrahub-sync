#!/usr/bin/python
# -*- coding: utf-8 -*-

import ipaddress
import json
import re
from typing import Any

import requests
import urllib3
from ansible.module_utils.basic import AnsibleModule
from infrahub_sdk import Config, InfrahubClientSync
from pydantic import AliasChoices, BaseModel, Field, model_validator


DOCUMENTATION = r"""
---
module: f5_infrahub_sync
short_description: Synchronize F5 BIG-IP LTM VIPs, pools, pool members and backends into Infrahub
version_added: "1.0.0"
description:
  - Reads the virtual servers of an F5 BIG-IP HA pair and synchronizes the in-scope VIPs and their pools into Infrahub.
  - A VIP is in scope when it matches I(vip_include_list), or when the list is empty.
  - Only in-scope VIPs are added, updated or removed. Out-of-scope VIPs in Infrahub are never touched.
  - Pool members and backends (nodes) of the pools attached to in-scope VIPs are synchronized as well.
  - Pools that were attached to an in-scope VIP during the run and have no VIPs left afterwards are removed, together with their pool members.
  - Backends that are no longer referenced by any pool member in Infrahub are removed.
  - The F5networksVIP, F5networksPool, F5networksPoolMember and F5networksBackend schema must already be loaded into Infrahub.
  - The LoadbalancerLTMHAGroup I(ha_group) must already exist in Infrahub on I(infrahub_branch), otherwise the module fails.
requirements:
  - python >= 3.10
  - infrahub-sdk
  - requests
  - pydantic >= 2
options:
  bigip_host:
    description: Management address or hostname of the BIG-IP HA pair.
    type: str
    required: true
  bigip_username:
    description: BIG-IP user with read access to LTM virtual servers.
    type: str
    required: true
  bigip_password:
    description: Password of I(bigip_username). Store it in Ansible Vault.
    type: str
    required: true
  bigip_validate_certs:
    description: Verify the BIG-IP TLS certificate.
    type: bool
    default: false
  ha_group:
    description: Name of the Infrahub C(LoadbalancerLTMHAGroup) the VIPs belong to.
    type: str
    required: true
  infrahub_address:
    description: URL of the Infrahub instance.
    type: str
    required: true
  infrahub_api_token:
    description: Infrahub API token. Store it in Ansible Vault.
    type: str
    required: true
  infrahub_branch:
    description: Infrahub branch the changes are written to.
    type: str
    default: VK_F5_SYNC
  vip_include_list:
    description:
      - VIPs to synchronize, in C(/partition/name) form, for example C(/Common/vs_web_01).
      - An empty list synchronizes every VIP of the HA group.
      - Wildcards and app services are not supported.
    type: list
    elements: str
    default: []
  allow_remove_all:
    description:
      - Allow the sync to remove every in-scope VIP of the HA group when BIG-IP has no in-scope VIPs with a pool.
      - Without this, the module fails instead of removing them.
    type: bool
    default: false
notes:
  - Supports check mode. In check mode the planned changes are reported and nothing is written to Infrahub.
author:
  - Vladimir Kupriyanov (@vkupriya)
"""

EXAMPLES = r"""
- name: Sync all VIPs of the HA group
  f5_infrahub_sync:
    bigip_host: 192.168.10.122
    bigip_username: admin
    bigip_password: "{{ vault_bigip_password }}"
    ha_group: ltm-ha-grp01
    infrahub_address: http://192.168.10.57:8000
    infrahub_api_token: "{{ vault_infrahub_api_token }}"

- name: Sync only selected VIPs
  f5_infrahub_sync:
    bigip_host: 192.168.10.122
    bigip_username: admin
    bigip_password: "{{ vault_bigip_password }}"
    ha_group: ltm-ha-grp01
    infrahub_address: http://192.168.10.57:8000
    infrahub_api_token: "{{ vault_infrahub_api_token }}"
    vip_include_list:
      - /Common/vs_web_01
      - /Prod/vs_api_01
"""

RETURN = r"""
added:
  description: VIPs created in Infrahub, or planned to be created in check mode.
  returned: always
  type: list
  elements: str
  sample: ["/Common/vs_web_01"]
updated:
  description: VIPs updated in Infrahub, or planned to be updated in check mode.
  returned: always
  type: list
  elements: str
  sample: ["/Common/vs_api_01"]
removed:
  description: VIPs deleted from Infrahub, or planned to be deleted in check mode.
  returned: always
  type: list
  elements: str
  sample: ["/Common/vs_old_01"]
pools_removed:
  description: Orphaned pools deleted from Infrahub, or planned to be deleted in check mode.
  returned: always
  type: list
  elements: str
  sample: ["/Common/pool_old_01"]
backends_added:
  description: Backends created in Infrahub, or planned to be created in check mode.
  returned: always
  type: list
  elements: str
  sample: ["/Common/SERVER11-ELBANCO.LOCAL"]
backends_updated:
  description: Backends updated in Infrahub, or planned to be updated in check mode.
  returned: always
  type: list
  elements: str
  sample: ["/Common/lon-lab-srv10"]
backends_removed:
  description: Backends no longer referenced by any pool member, deleted from Infrahub or planned to be deleted in check mode.
  returned: always
  type: list
  elements: str
  sample: ["/Common/SERVER99-OLD.LOCAL"]
pool_members_added:
  description: Pool members created in Infrahub, or planned to be created in check mode, as C(pool -> backend:port).
  returned: always
  type: list
  elements: str
  sample: ["/Common/BLUE_POOL -> /Common/SERVER11-ELBANCO.LOCAL:8888"]
pool_members_updated:
  description: Pool members whose state changed in Infrahub, or planned to change in check mode, as C(pool -> backend:port).
  returned: always
  type: list
  elements: str
  sample: ["/Common/BLUE_POOL -> /Common/SERVER12-ELBANCO.LOCAL:8888"]
pool_members_removed:
  description: Pool members deleted from Infrahub, or planned to be deleted in check mode, as C(pool -> backend:port).
  returned: always
  type: list
  elements: str
  sample: ["/Common/BLUE_POOL -> /Common/SERVER13-ELBANCO.LOCAL:8888"]
differences:
  description: For each updated VIP, the fields that differ between F5 (C(f5)) and Infrahub (C(infrahub)).
  returned: always
  type: dict
  sample: {"/Common/vs_api_01": {"destination_port": {"f5": 443, "infrahub": 80}}}
"""


VIP_NAME_RE = re.compile(r"^/[^/\s]+/[^/\s]+$")
FQDN_ADDRESS_FAMILIES = {"ipv4": "ipv4", "ipv6": "ipv6", "any": "all"}

VIPS_QUERY = """
query F5vips {
  F5networksVIP(ltm_ha_group__name__value: __HA_GROUP__) {
    edges {
      node {
        id
        object_name { value }
        partition { value }
        destination_address { value }
        destination_service_port { value }
        destination_partition { value }
        source_address { value }
        pool { node { pool_name { value } } }
      }
    }
  }
}
"""

POOLS_QUERY = """
query F5pools {
  F5networksPool(ltm_ha_group__name__value: __HA_GROUP__) {
    edges {
      node {
        id
        pool_name { value }
      }
    }
  }
}
"""

BACKENDS_QUERY = """
query F5backends {
  F5networksBackend(ltm_ha_group__name__value: __HA_GROUP__) {
    edges {
      node {
        id
        object_name { value }
        partition { value }
        ip_address { value }
        fqdn_name { value }
        fqdn_address_family { value }
        fqdn_autopopulate { value }
        state { value }
      }
    }
  }
}
"""

POOL_MEMBERS_QUERY = """
query F5poolmembers {
  F5networksPoolMember(ltm_ha_group__name__value: __HA_GROUP__) {
    edges {
      node {
        id
        service_port { value }
        state { value }
        pool { node { id pool_name { value } } }
        backend { node { object_name { value } partition { value } } }
      }
    }
  }
}
"""


class F5NetworksLTMHAGroup(BaseModel):
    name: str | None = None
    id: str | None = None


class F5NetworksPool(BaseModel):
    object_name: str
    partition: str
    ltm_ha_group: F5NetworksLTMHAGroup

    @property
    def pool_name(self) -> str:
        return f"/{self.partition}/{self.object_name}"

    @property
    def infrahub_name(self) -> str:
        return f"{self.ltm_ha_group.name}@{self.pool_name}"


class F5NetworksBackend(BaseModel):
    object_name: str
    partition: str
    ltm_ha_group: F5NetworksLTMHAGroup
    ip_address: str | None = None
    fqdn_name: str | None = None
    fqdn_address_family: str = "all"
    fqdn_autopopulate: bool = False
    state: str = "user_up"

    @property
    def backend_name(self) -> str:
        return f"/{self.partition}/{self.object_name}"


class F5NetworksPoolMember(BaseModel):
    pool: F5NetworksPool
    backend: F5NetworksBackend
    service_port: int
    state: str = "user_up"

    @property
    def member_key(self) -> tuple[str, str, int]:
        return (self.pool.pool_name, self.backend.backend_name, self.service_port)

    @property
    def member_name(self) -> str:
        return f"{self.pool.pool_name} -> {self.backend.backend_name}:{self.service_port}"


class F5NetworksVIP(BaseModel):
    object_name: str = Field(validation_alias=AliasChoices("name", "object_name"))
    partition: str
    ltm_ha_group: F5NetworksLTMHAGroup
    destination_address: str
    destination_partition: str
    destination_service_port: int
    source_address: str = Field(validation_alias=AliasChoices("source", "source_address"))
    pool: F5NetworksPool | None = None

    @property
    def vip_name(self) -> str:
        return f"/{self.partition}/{self.object_name}"

    @property
    def infrahub_name(self) -> str:
        return f"{self.ltm_ha_group.name}@{self.vip_name}"

    @model_validator(mode="before")
    @classmethod
    def split_destination(cls, data: Any) -> Any:
        if isinstance(data, dict) and "destination" in data:
            data = dict(data)
            destination = data.pop("destination")
            destination_partition, _, destination_with_port = destination.strip("/").rpartition("/")
            destination_address, _, destination_service_port = destination_with_port.rpartition(":")
            data["destination_address"] = destination_address + "/32"
            data["destination_partition"] = destination_partition or "Common"
            data["destination_service_port"] = int(destination_service_port)
        return data


def is_in_scope(vip_name: str, include: set[str]) -> bool:
    return not include or vip_name in include


def vip_differences(f5_vip: F5NetworksVIP, infra_vip: F5NetworksVIP) -> dict[str, dict[str, Any]]:
    f5_data = f5_vip.model_dump()
    infra_data = infra_vip.model_dump()
    return {
        field: {"f5": value, "infrahub": infra_data.get(field)}
        for field, value in f5_data.items()
        if value != infra_data.get(field)
    }


def fetch_bigip_items(module: AnsibleModule, path: str, query: dict[str, str] | None = None) -> list[dict]:
    params = module.params
    url = f"https://{params['bigip_host']}/mgmt/tm/ltm/{path}"
    try:
        response = requests.get(
            url,
            auth=(params["bigip_username"], params["bigip_password"]),
            verify=params["bigip_validate_certs"],
            headers={"Content-Type": "application/json"},
            params=query,
            timeout=30,
        )
    except requests.RequestException as exc:
        module.fail_json(msg=f"Failed to query BIG-IP {path}: {exc}")

    if response.status_code != 200:
        module.fail_json(msg=f"Failed to query BIG-IP {path}. HTTP {response.status_code}: {response.text}")

    try:
        body = response.json()
    except ValueError:
        module.fail_json(msg=f"BIG-IP {path} response is not JSON. Refusing to sync.")
    if not isinstance(body, dict) or "kind" not in body:
        module.fail_json(msg=f"BIG-IP {path} response is not a collection. Refusing to sync.")

    return body.get("items", [])


def has_destination(destination: str) -> bool:
    destination_with_port = destination.strip("/").rpartition("/")[2]
    return bool(destination_with_port.rpartition(":")[0])


def build_f5_vips(items: list[dict], ha_group: F5NetworksLTMHAGroup, include: set[str]) -> dict[str, F5NetworksVIP]:
    vips = {}
    for item in items:
        if not is_in_scope(f"/{item['partition']}/{item['name']}", include):
            continue
        if not item.get("pool") or not has_destination(item.get("destination", "")):
            continue
        _, pool_partition, pool_object_name = item["pool"].split("/")
        item = dict(item)
        item["pool"] = F5NetworksPool(object_name=pool_object_name, partition=pool_partition, ltm_ha_group=ha_group)
        item["ltm_ha_group"] = ha_group
        vip = F5NetworksVIP(**item)
        vips[vip.vip_name] = vip
    return vips


def fetch_infrahub_vips(
    client: InfrahubClientSync, ha_group: F5NetworksLTMHAGroup, include: set[str]
) -> tuple[dict[str, F5NetworksVIP], dict[str, str]]:
    query = VIPS_QUERY.replace("__HA_GROUP__", json.dumps(ha_group.name))
    resp = client.execute_graphql(query=query)

    vips = {}
    ids = {}
    edges = ((resp or {}).get("F5networksVIP") or {}).get("edges") or []
    for edge in edges:
        node = edge["node"]
        vip_name = f"/{node['partition']['value']}/{node['object_name']['value']}"
        if not is_in_scope(vip_name, include):
            continue

        pool = None
        pool_node = (node["pool"] or {}).get("node")
        if pool_node:
            _, pool_partition, pool_object_name = pool_node["pool_name"]["value"].split("/")
            pool = F5NetworksPool(object_name=pool_object_name, partition=pool_partition, ltm_ha_group=ha_group)

        vip = F5NetworksVIP(
            object_name=node["object_name"]["value"],
            partition=node["partition"]["value"],
            ltm_ha_group=ha_group,
            destination_address=node["destination_address"]["value"],
            destination_partition=node["destination_partition"]["value"],
            destination_service_port=node["destination_service_port"]["value"],
            source_address=node["source_address"]["value"],
            pool=pool,
        )
        vips[vip.vip_name] = vip
        ids[vip.vip_name] = node["id"]
    return vips, ids


def split_member_name(name: str) -> tuple[str, int]:
    for separator in (":", "."):
        node_name, _, port = name.rpartition(separator)
        if node_name and port.isdigit():
            return node_name, int(port)
    raise ValueError(f"Unable to read node name and port from pool member '{name}'")


def state_from_session(session: str | None) -> str:
    return "user_down" if session == "user-disabled" else "user_up"


def host_with_prefix(address: str | None) -> str | None:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return None
    return f"{ip}/{ip.max_prefixlen}"


def build_f5_backend(
    object_name: str, partition: str, address: str | None, node: dict | None, ha_group: F5NetworksLTMHAGroup
) -> F5NetworksBackend:
    node = node or {}
    fqdn = node.get("fqdn") or {}
    return F5NetworksBackend(
        object_name=object_name,
        partition=partition,
        ltm_ha_group=ha_group,
        ip_address=host_with_prefix(node.get("address", address)),
        fqdn_name=fqdn.get("tmName"),
        fqdn_address_family=FQDN_ADDRESS_FAMILIES.get(fqdn.get("addressFamily"), "all"),
        fqdn_autopopulate=fqdn.get("autopopulate") == "enabled",
        state=state_from_session(node.get("session")),
    )


def build_f5_pool_members(
    pools: list[dict],
    nodes: dict[tuple[str, str], dict],
    ha_group: F5NetworksLTMHAGroup,
    pool_names: set[str],
) -> tuple[dict[tuple[str, str, int], F5NetworksPoolMember], dict[str, F5NetworksBackend]]:
    members = {}
    backends = {}
    for item in pools:
        if f"/{item['partition']}/{item['name']}" not in pool_names:
            continue
        pool = F5NetworksPool(object_name=item["name"], partition=item["partition"], ltm_ha_group=ha_group)
        for member in (item.get("membersReference") or {}).get("items", []):
            node_name, service_port = split_member_name(member["name"])
            partition = member["partition"]
            backend = build_f5_backend(
                node_name, partition, member.get("address"), nodes.get((partition, node_name)), ha_group
            )
            backends.setdefault(backend.backend_name, backend)
            pool_member = F5NetworksPoolMember(
                pool=pool,
                backend=backend,
                service_port=service_port,
                state=state_from_session(member.get("session")),
            )
            members[pool_member.member_key] = pool_member
    return members, backends


def gql_value(node: dict, key: str) -> Any:
    return (node.get(key) or {}).get("value")


def fetch_infrahub_pool_ids(client: InfrahubClientSync, ha_group: F5NetworksLTMHAGroup) -> dict[str, str]:
    query = POOLS_QUERY.replace("__HA_GROUP__", json.dumps(ha_group.name))
    resp = client.execute_graphql(query=query)
    edges = ((resp or {}).get("F5networksPool") or {}).get("edges") or []
    return {edge["node"]["pool_name"]["value"]: edge["node"]["id"] for edge in edges}


def fetch_infrahub_backends(
    client: InfrahubClientSync, ha_group: F5NetworksLTMHAGroup
) -> dict[str, tuple[F5NetworksBackend, str]]:
    query = BACKENDS_QUERY.replace("__HA_GROUP__", json.dumps(ha_group.name))
    resp = client.execute_graphql(query=query)
    edges = ((resp or {}).get("F5networksBackend") or {}).get("edges") or []

    backends = {}
    for edge in edges:
        node = edge["node"]
        backend = F5NetworksBackend(
            object_name=gql_value(node, "object_name"),
            partition=gql_value(node, "partition"),
            ltm_ha_group=ha_group,
            ip_address=gql_value(node, "ip_address"),
            fqdn_name=gql_value(node, "fqdn_name"),
            fqdn_address_family=gql_value(node, "fqdn_address_family") or "all",
            fqdn_autopopulate=bool(gql_value(node, "fqdn_autopopulate")),
            state=gql_value(node, "state") or "user_up",
        )
        backends[backend.backend_name] = (backend, node["id"])
    return backends


def fetch_infrahub_pool_members(
    client: InfrahubClientSync, ha_group: F5NetworksLTMHAGroup
) -> dict[tuple[str, str, int], tuple[F5NetworksPoolMember, str, str]]:
    query = POOL_MEMBERS_QUERY.replace("__HA_GROUP__", json.dumps(ha_group.name))
    resp = client.execute_graphql(query=query)
    edges = ((resp or {}).get("F5networksPoolMember") or {}).get("edges") or []

    members = {}
    for edge in edges:
        node = edge["node"]
        pool_node = node["pool"]["node"]
        backend_node = node["backend"]["node"]
        _, pool_partition, pool_object_name = pool_node["pool_name"]["value"].split("/")
        member = F5NetworksPoolMember(
            pool=F5NetworksPool(object_name=pool_object_name, partition=pool_partition, ltm_ha_group=ha_group),
            backend=F5NetworksBackend(
                object_name=gql_value(backend_node, "object_name"),
                partition=gql_value(backend_node, "partition"),
                ltm_ha_group=ha_group,
            ),
            service_port=gql_value(node, "service_port"),
            state=gql_value(node, "state") or "user_up",
        )
        members[member.member_key] = (member, node["id"], pool_node["id"])
    return members


def find_orphaned_pools(
    client: InfrahubClientSync,
    candidates: dict[str, F5NetworksPool],
    leaving_ids: set[str],
    arriving: set[str],
) -> list[tuple[str, Any]]:
    orphans = []
    for infrahub_name, pool in candidates.items():
        if infrahub_name in arriving:
            continue
        matches = client.filters(kind="F5networksPool", name__value=infrahub_name)
        if not matches:
            continue
        node = matches[0]
        node.vips.fetch()
        remaining = [peer for peer in node.vips.peers if peer.id not in leaving_ids]
        if not remaining:
            orphans.append((pool.pool_name, node))
    return orphans


def save_pool(client: InfrahubClientSync, pool: F5NetworksPool, ha_node):
    node = client.create(
        kind="F5networksPool",
        object_name=pool.object_name,
        partition=pool.partition,
        ltm_ha_group=ha_node,
    )
    node.save(allow_upsert=True)
    return node


def save_vip(client: InfrahubClientSync, vip: F5NetworksVIP, ha_node):
    pool_node = save_pool(client, vip.pool, ha_node) if vip.pool else None
    node = client.create(
        kind="F5networksVIP",
        object_name=vip.object_name,
        partition=vip.partition,
        destination_address=vip.destination_address,
        destination_partition=vip.destination_partition,
        destination_service_port=vip.destination_service_port,
        source_address=vip.source_address,
        pool=pool_node,
        ltm_ha_group=ha_node,
    )
    node.save(allow_upsert=True)


def save_backend(client: InfrahubClientSync, backend: F5NetworksBackend, ha_node):
    node = client.create(
        kind="F5networksBackend",
        object_name=backend.object_name,
        partition=backend.partition,
        ip_address=backend.ip_address,
        fqdn_name=backend.fqdn_name,
        fqdn_address_family=backend.fqdn_address_family,
        fqdn_autopopulate=backend.fqdn_autopopulate,
        state=backend.state,
        ltm_ha_group=ha_node,
    )
    node.save(allow_upsert=True)


def save_pool_member(client: InfrahubClientSync, member: F5NetworksPoolMember, pool_id: str, backend_id: str, ha_node):
    node = client.create(
        kind="F5networksPoolMember",
        service_port=member.service_port,
        state=member.state,
        pool=pool_id,
        backend=backend_id,
        ltm_ha_group=ha_node,
    )
    node.save(allow_upsert=True)


def run_sync(module: AnsibleModule) -> dict[str, Any]:
    params = module.params
    include = set(params["vip_include_list"] or [])
    invalid = sorted(entry for entry in include if not VIP_NAME_RE.match(entry))
    if invalid:
        module.fail_json(msg=f"vip_include_list entries must be in /partition/name form: {invalid}")

    if not params["bigip_validate_certs"]:
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

    client = InfrahubClientSync(
        config=Config(
            address=params["infrahub_address"],
            api_token=params["infrahub_api_token"],
            default_branch=params["infrahub_branch"],
            max_concurrent_execution=10,
        )
    )

    ha_nodes = client.filters(kind="LoadbalancerLTMHAGroup", name__value=params["ha_group"])
    if not ha_nodes:
        module.fail_json(
            msg=f"LoadbalancerLTMHAGroup '{params['ha_group']}' does not exist in Infrahub branch "
            f"'{params['infrahub_branch']}'. Create it before running the sync."
        )
    ha_obj = ha_nodes[0]
    ha_group = F5NetworksLTMHAGroup(name=params["ha_group"], id=ha_obj.id)

    f5_vips = build_f5_vips(fetch_bigip_items(module, "virtual"), ha_group, include)
    infra_vips, infra_ids = fetch_infrahub_vips(client, ha_group, include)

    if infra_vips and not f5_vips and not params["allow_remove_all"]:
        module.fail_json(
            msg=f"BIG-IP has no in-scope VIPs with a pool, but Infrahub holds {len(infra_vips)} VIP(s) "
            f"for '{params['ha_group']}'. Refusing to remove them. Set allow_remove_all=true if this is intended."
        )

    synced_pools = {vip.pool.pool_name for vip in f5_vips.values() if vip.pool}
    f5_nodes = {(node["partition"], node["name"]): node for node in fetch_bigip_items(module, "node")}
    f5_members, f5_backends = build_f5_pool_members(
        fetch_bigip_items(module, "pool", {"expandSubcollections": "true"}),
        f5_nodes,
        ha_group,
        synced_pools,
    )
    infra_members = fetch_infrahub_pool_members(client, ha_group)
    infra_backends = fetch_infrahub_backends(client, ha_group)

    to_add = [vip for name, vip in f5_vips.items() if name not in infra_vips]
    to_update = [vip for name, vip in f5_vips.items() if name in infra_vips and vip != infra_vips[name]]
    to_remove = [vip for name, vip in infra_vips.items() if name not in f5_vips]

    candidates: dict[str, F5NetworksPool] = {}
    leaving_ids: set[str] = set()
    for vip in to_remove:
        leaving_ids.add(infra_ids[vip.vip_name])
        if vip.pool:
            candidates[vip.pool.infrahub_name] = vip.pool
    for vip in to_update:
        old = infra_vips[vip.vip_name]
        if old.pool and old.pool != vip.pool:
            candidates[old.pool.infrahub_name] = old.pool
            leaving_ids.add(infra_ids[vip.vip_name])

    arriving = {vip.pool.infrahub_name for vip in to_add + to_update if vip.pool}
    orphans = find_orphaned_pools(client, candidates, leaving_ids, arriving)
    orphan_pool_ids = {node.id for _, node in orphans}

    member_adds = [member for key, member in f5_members.items() if key not in infra_members]
    member_updates = [
        (member, infra_members[key][1])
        for key, member in f5_members.items()
        if key in infra_members and member.state != infra_members[key][0].state
    ]
    member_removes = [
        (member, member_id)
        for key, (member, member_id, pool_id) in infra_members.items()
        if (key not in f5_members and member.pool.pool_name in synced_pools) or pool_id in orphan_pool_ids
    ]
    removed_member_ids = {member_id for _, member_id in member_removes}

    referenced_backends = {
        member.backend.backend_name
        for key, (member, member_id, _) in infra_members.items()
        if member_id not in removed_member_ids
    }
    backend_adds = [backend for name, backend in f5_backends.items() if name not in infra_backends]
    backend_updates = [
        backend
        for name, backend in f5_backends.items()
        if name in infra_backends and backend != infra_backends[name][0]
    ]
    backend_removes = [
        name for name in infra_backends if name not in f5_backends and name not in referenced_backends
    ]

    result = {
        "changed": bool(
            to_add
            or to_update
            or to_remove
            or orphans
            or backend_adds
            or backend_updates
            or backend_removes
            or member_adds
            or member_updates
            or member_removes
        ),
        "added": [vip.vip_name for vip in to_add],
        "updated": [vip.vip_name for vip in to_update],
        "removed": [vip.vip_name for vip in to_remove],
        "pools_removed": [name for name, _ in orphans],
        "backends_added": [backend.backend_name for backend in backend_adds],
        "backends_updated": [backend.backend_name for backend in backend_updates],
        "backends_removed": backend_removes,
        "pool_members_added": [member.member_name for member in member_adds],
        "pool_members_updated": [member.member_name for member, _ in member_updates],
        "pool_members_removed": [member.member_name for member, _ in member_removes],
        "differences": {
            vip.vip_name: vip_differences(vip, infra_vips[vip.vip_name]) for vip in to_update
        },
    }

    if module.check_mode:
        return result

    for vip in to_remove:
        client.get(kind="F5networksVIP", name__value=vip.infrahub_name).delete()

    for vip in to_update + to_add:
        save_vip(client, vip, ha_obj)

    for _, member_id in member_removes:
        client.get(kind="F5networksPoolMember", id=member_id).delete()

    for _, node in orphans:
        node.delete()

    for name in backend_removes:
        client.get(kind="F5networksBackend", id=infra_backends[name][1]).delete()

    for backend in backend_adds + backend_updates:
        save_backend(client, backend, ha_obj)

    pool_ids = fetch_infrahub_pool_ids(client, ha_group)
    backend_ids = {name: backend_id for name, (_, backend_id) in fetch_infrahub_backends(client, ha_group).items()}

    for member, member_id in member_updates:
        node = client.get(kind="F5networksPoolMember", id=member_id)
        node.state.value = member.state
        node.save()

    for member in member_adds:
        save_pool_member(
            client,
            member,
            pool_ids[member.pool.pool_name],
            backend_ids[member.backend.backend_name],
            ha_obj,
        )

    return result


def main():
    module = AnsibleModule(
        argument_spec=dict(
            bigip_host=dict(type="str", required=True),
            bigip_username=dict(type="str", required=True),
            bigip_password=dict(type="str", required=True, no_log=True),
            bigip_validate_certs=dict(type="bool", default=False),
            ha_group=dict(type="str", required=True),
            infrahub_address=dict(type="str", required=True),
            infrahub_api_token=dict(type="str", required=True, no_log=True),
            infrahub_branch=dict(type="str", default="VK_F5_SYNC"),
            vip_include_list=dict(type="list", elements="str", default=[]),
            allow_remove_all=dict(type="bool", default=False),
        ),
        supports_check_mode=True,
    )

    try:
        result = run_sync(module)
    except Exception as exc:
        module.fail_json(msg=f"F5 to Infrahub sync failed: {exc}")

    module.exit_json(**result)


if __name__ == "__main__":
    main()
