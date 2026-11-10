from infrahub_sdk import InfrahubClientSync, Config
import requests
from typing import Any
from pydantic import BaseModel, computed_field, Field, model_validator, AliasChoices
import json
import urllib3
from pprint import pprint


VIP_ACCEPT_LIST = []

# Suppress SSL warnings for self-signed certificates
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# Configuration Configuration
BIGIP_HA_GROUP = "ltm-ha-grp01"
BIGIP_HOST = "192.168.10.122"
USERNAME = "admin"
PASSWORD = "kubecodeadmin"
INFRAHUB_ADDRESS = "http://192.168.10.57:8000"
INFRAHUB_API_TOKEN = "06438eb2-8019-4776-878c-0941b1f1d1ec"

class F5NetworksLTMHAGroup(BaseModel):
    name: str | None = None
    id: str | None = None

class F5NetworksPool(BaseModel):
    object_name: str | None = None
    partition: str | None = None
    @computed_field
    @property
    def name(self) -> str:
        return f'/{self.partition}/{self.object_name}'

class F5NetworksVIP(BaseModel):
    object_name: str = Field(validation_alias=AliasChoices("name", "object_name"))
    partition: str
    ltm_ha_group: F5NetworksLTMHAGroup
    destination_address: str
    destination_partition: str
    destination_service_port: int
    source_address: str = Field(validation_alias=AliasChoices("source", "source_address"))
    pool: F5NetworksPool
    traffic_profile: str | None = None
    rules: list[str] | None = None
    @computed_field
    @property
    def name(self) -> str:
        return f'{self.ltm_ha_group.name}:/{self.partition}/{self.object_name}'
    @computed_field
    @property
    def vip_name(self) -> str:
        return f'/{self.partition}/{self.object_name}'
    @model_validator(mode='before')
    @classmethod
    def split_destination(cls, data: Any) -> Any:
        # Check if we are receiving a dictionary and if 'full_name' is provided
        if isinstance(data, dict) and 'destination' in data:
            destination = data.pop('destination')  # Remove the raw input field
            
            _, destination_partition, destination_with_port = destination.split('/')
            
            destination_address, destination_service_port = destination_with_port.split(':')
            destination_address = destination_address + '/32'

            data['destination_address'] = destination_address
            data['destination_partition'] = destination_partition
            data['destination_service_port'] = int(destination_service_port)
            
        return data

def main():
    # Fetching all VIPs and Pools from F5 HA pair - if fetching only specific, need to compare those against VIP_INCLUDE_LIST, if empty will take all;
    # creating Lists of Pydantic objects
    # Fetching all VIPs & Pools using GraphQL query from Infrahub, filtering via VIP only matching F5 HA Pair and potentially Service Now Support Group;
    # First parsing would ensure that all those F5 Objects are present & updated in Infrahub
    # Second parsing in opposite direction ensure that those no longer in F5 should be deleted (for now just delete those)
    # Need to add -diff option to show only diff without applying

    config = Config(
            address=INFRAHUB_ADDRESS,
            api_token=INFRAHUB_API_TOKEN,
            default_branch="VK_F5_SYNC",
            max_concurrent_execution=10
        )
    
    client = InfrahubClientSync(config=config)

    # Getting LTM HA GROUP

    ltm_ha_group_obj = client.get(kind="LoadbalancerLTMHAGroup", name__value=BIGIP_HA_GROUP)

    ltm_ha_group = F5NetworksLTMHAGroup(**{
        "name": ltm_ha_group_obj.name.value,
        "id": ltm_ha_group_obj.id
    })
    
    # fetching all virtuals (vips)
    url = f"https://{BIGIP_HOST}/mgmt/tm/ltm/virtual"

    try:
        response = requests.get(
            url, 
            auth=(USERNAME, PASSWORD), 
            verify=False,
            headers={"Content-Type": "application/json"}
        )
        
        if response.status_code == 200:
            data = response.json()
        else:
            print(f"Failed to vips. HTTP {response.status_code}: {response.text}")

    except Exception as e:
        print(f"An error occurred: {e}")


    vips_f5 = {}

    for v in data["items"]:
        if v["pool"]:
            _, pool_partition, pool_obj_name = v["pool"].split("/")
            v["pool"] = F5NetworksPool(**{
                "object_name": pool_obj_name,
                "partition": pool_partition
            })
            v["ltm_ha_group"] = ltm_ha_group
            obj = F5NetworksVIP(**v)
            pprint(obj.model_dump())
            vips_f5[obj.vip_name] = obj

    print("VIPS_F5: ", vips_f5)

    query = """ 
    query F5vips { 
    F5networksVIP(ltm_ha_group__name__value: "ltm-ha-grp01") { 
        edges {
        node {
            name {
            value
            }
            object_name {
            value
            }
            partition {
            value
            }
            destination_address {
            value
            }
            destination_service_port {
            value
            }
            destination_partition {
            value
            }
            source_address {
            value
            }
            pool {
            node {
                name {
                value
                }
            }
            }
            ltm_ha_group {
            node {
                name {
                value
                }
            }
            }
        }
        }
    }
    }
    """

    resp = client.execute_graphql(query=query)

    vips_infrahub = {}
    if resp:
        vips = resp["F5networksVIP"]["edges"]
        for v in vips:
            is_pool = v["node"]["pool"].get("node")
            if is_pool:
                pool_name = v["node"]["pool"]["node"]["name"]["value"]
                _, pool_partition, pool_obj_name = pool_name.split("/")
                pool = F5NetworksPool(**{
                    "object_name": pool_obj_name,
                    "partition": pool_partition
                })
            else:
                pool = F5NetworksPool(**{})
            vip = {
                #"name": v["node"]["name"]["value"],
                "pool": pool,
                "destination_address": v["node"]["destination_address"]["value"],
                "destination_partition": v["node"]["destination_partition"]["value"],
                "destination_service_port": v["node"]["destination_service_port"]["value"],
                "source_address": v["node"]["source_address"]["value"],
                "object_name": v["node"]["object_name"]["value"],
                "partition": v["node"]["partition"]["value"],
                "ltm_ha_group": ltm_ha_group,
            }
            obj = F5NetworksVIP(**vip)
            vips_infrahub[obj.vip_name] = obj

    infrahub_vips_to_remove = []
    infrahub_vips_to_add = []
    infrahub_vips_to_update = []

    for k, v in vips_f5.items():
        if k in vips_infrahub:
            if v != vips_infrahub[k]:
                infrahub_vips_to_update.append(v)
        else:
            infrahub_vips_to_add.append(v)

    for k, v in vips_infrahub.items():
        if k not in vips_f5:
            infrahub_vips_to_remove.append(v)

    print("Adding VIPs: ")
    if infrahub_vips_to_add:
        for vip in infrahub_vips_to_add:
            vip_dict = vip.model_dump()
            pool_data = vip_dict["pool"]
            pool_node = client.create(kind="F5networksPool", **pool_data)
            pool_node.save(allow_upsert=True)
            vip_dict["pool"] = pool_node
            dst_obj = client.create(kind="F5networksVIP", **vip_dict)
            res = dst_obj.save(allow_upsert=True)

    print("Updating VIPs: ")
    if infrahub_vips_to_update:
        for vip in infrahub_vips_to_update:
            dst_obj = client.create(kind="F5networksVIP", **vip.model_dump() )
            res = dst_obj.save(allow_upsert=True)

    pprint("Removing VIPs: ")
    if infrahub_vips_to_remove:
        for vip in infrahub_vips_to_remove:
            dst_obj = client.get(kind="F5networksVIP", name__value=vip.name )
            res = dst_obj.delete()
    
    # print("VIPs to Add: ", infrahub_vips_to_add)
    # print("VIPs to Remove: ", infrahub_vips_to_remove)
    # print("VIPs to Update: ", infrahub_vips_to_update)

    

if __name__ == "__main__":
    main()