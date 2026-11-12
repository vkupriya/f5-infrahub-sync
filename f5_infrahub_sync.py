from infrahub_sdk import InfrahubClientSync, Config
import requests
from typing import Any
from pydantic import BaseModel, computed_field, Field, model_validator, AliasChoices
import urllib3


# Configuration
BIGIP_HA_GROUP = "ltm-ha-grp01"
BIGIP_HOST = "192.168.10.122"
USERNAME = "admin"
PASSWORD = "kubecodeadmin"
INFRAHUB_ADDRESS = "http://192.168.10.57:8000"
INFRAHUB_API_TOKEN = "06438eb2-8019-4776-878c-0941b1f1d1ec"
INFRAHUB_BRANCH = "VK_F5_SYNC"

VIP_ACCEPT_LIST = []

# Suppress SSL warnings for self-signed certificates
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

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
        return f"{self.ltm_ha_group.name}:{self.pool_name}"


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
        return f"{self.ltm_ha_group.name}:{self.vip_name}"

    @model_validator(mode="before")
    @classmethod
    def split_destination(cls, data: Any) -> Any:
        if isinstance(data, dict) and "destination" in data:
            data = dict(data)
            destination = data.pop("destination")
            _, destination_partition, destination_with_port = destination.split("/")
            destination_address, destination_service_port = destination_with_port.split(":")
            data["destination_address"] = destination_address + "/32"
            data["destination_partition"] = destination_partition
            data["destination_service_port"] = int(destination_service_port)
        return data


def fetch_f5_virtuals() -> list[dict]:
    url = f"https://{BIGIP_HOST}/mgmt/tm/ltm/virtual"
    response = requests.get(
        url,
        auth=(USERNAME, PASSWORD),
        verify=False,
        headers={"Content-Type": "application/json"},
        timeout=30,
    )
    if response.status_code != 200:
        raise RuntimeError(f"Failed to query BIG-IP virtuals. HTTP {response.status_code}: {response.text}")
    return response.json().get("items", [])


def build_f5_vips(items: list[dict], ha_group: F5NetworksLTMHAGroup) -> dict[str, F5NetworksVIP]:
    vips = {}
    for item in items:
        if not item.get("pool"):
            continue
        _, pool_partition, pool_object_name = item["pool"].split("/")
        item = dict(item)
        item["pool"] = F5NetworksPool(object_name=pool_object_name, partition=pool_partition, ltm_ha_group=ha_group)
        item["ltm_ha_group"] = ha_group
        vip = F5NetworksVIP(**item)
        vips[vip.vip_name] = vip
    return vips


def fetch_infrahub_vips(client: InfrahubClientSync, ha_group: F5NetworksLTMHAGroup) -> tuple[dict[str, F5NetworksVIP], dict[str, str]]:
    query = VIPS_QUERY.replace("__HA_GROUP__", f'"{ha_group.name}"')
    resp = client.execute_graphql(query=query)

    vips = {}
    ids = {}
    edges = ((resp or {}).get("F5networksVIP") or {}).get("edges") or []
    for edge in edges:
        node = edge["node"]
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


def find_orphaned_pools(client: InfrahubClientSync, candidates: dict[str, F5NetworksPool], leaving_ids: set[str], arriving: set[str]):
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


def main():
    config = Config(
        address=INFRAHUB_ADDRESS,
        api_token=INFRAHUB_API_TOKEN,
        default_branch=INFRAHUB_BRANCH,
        max_concurrent_execution=10,
    )
    client = InfrahubClientSync(config=config)

    ha_obj = client.get(kind="LoadbalancerLTMHAGroup", name__value=BIGIP_HA_GROUP)
    ha_group = F5NetworksLTMHAGroup(name=BIGIP_HA_GROUP, id=ha_obj.id)

    vips_f5 = build_f5_vips(fetch_f5_virtuals(), ha_group)
    vips_infrahub, infrahub_ids = fetch_infrahub_vips(client, ha_group)

    to_add = [vip for name, vip in vips_f5.items() if name not in vips_infrahub]
    to_update = [vip for name, vip in vips_f5.items() if name in vips_infrahub and vip != vips_infrahub[name]]
    to_remove = [vip for name, vip in vips_infrahub.items() if name not in vips_f5]

    candidates: dict[str, F5NetworksPool] = {}
    leaving_ids: set[str] = set()
    for vip in to_remove:
        leaving_ids.add(infrahub_ids[vip.vip_name])
        if vip.pool:
            candidates[vip.pool.infrahub_name] = vip.pool
    for vip in to_update:
        old = vips_infrahub[vip.vip_name]
        if old.pool and old.pool != vip.pool:
            candidates[old.pool.infrahub_name] = old.pool
            leaving_ids.add(infrahub_ids[vip.vip_name])

    arriving = {vip.pool.infrahub_name for vip in to_add + to_update if vip.pool}
    orphans = find_orphaned_pools(client, candidates, leaving_ids, arriving)

    print("Adding VIPs:", [vip.vip_name for vip in to_add])
    print("Updating VIPs:", [vip.vip_name for vip in to_update])
    print("Removing VIPs:", [vip.vip_name for vip in to_remove])
    print("Removing pools:", [name for name, _ in orphans])

    for vip in to_remove:
        client.get(kind="F5networksVIP", name__value=vip.infrahub_name).delete()

    for vip in to_update + to_add:
        save_vip(client, vip, ha_obj)

    for _, node in orphans:
        node.delete()


if __name__ == "__main__":
    main()
