# ReorderingOAI_FlexRIC

Two-gNB OAI (v2.3.0, rfsim) testbed for reordering-tolerant per-packet multipath (TCP RACK vs MPTCP),
extended with FlexRIC: both gNBs report their MAC/RLC state over E2 to a near-RT RIC, and an xApp feeds
a RAN-informed spraying controller (configuration `rack_ran`).

- Experiments (all configurations): [notes/experiment_runbook.md](notes/experiment_runbook.md)
- FlexRIC build, start order, the xApp and the controller: [notes/flexric_setup.md](notes/flexric_setup.md)
- Scripts: [scripts/README.md](scripts/README.md); xApp source and build: [flexric/](flexric/)

The original setup notes follow.

---

Image: urn:publicid:IDN+emulab.net+image+POWDER-Train-26:final-flux-5g-e2e.core-gnb
Profile used: https://www.powderwireless.net/show-profile.php?uuid=f4a37887-f0b0-11ef-af1a-e4434b2381fc



This is a repository which contains all the components - Core Network and RAN 

CoreNetwork is forked from https://gitlab.eurecom.fr/oai/cn5g/oai-cn5g-fed.git (Branch: 2024.w45)
RAN is forked from https://gitlab.eurecom.fr/oai/openairinterface5g.git (Branch: 2025.w42)

# I use a basic profile and clone my CoreNetwork and RAN, I  run the following:  
cd /local/repository/
rm -rf oai-cn5g-fed/
rm -rf openairinterface5g/

# Clone the following repositories
git clone --branch v2.1.0-1.2 --single-branch https://gitlab.eurecom.fr/oai/cn5g/oai-cn5g-fed.git  
git clone --branch v2.3.0 --single-branch https://gitlab.eurecom.fr/oai/openairinterface5g.git 

# Setup the core network 
cd /local/repository/
bash deploy-oai.sh cn 
cd /mydata/oai-cn5g/docker-compose/
sudo docker compose -f docker-compose-basic-nrf.yaml up -d

# Observe the AMF logs 
cd /mydata/oai-cn5g/docker-compose/
sudo docker logs -f oai-amf

#To start the gNB, we first made few changes in gnb.conf file present at /local/repository/etc/gnb.conf 
#This is because the gNB was not registering to the AMF 
#This occurs because the CoreNetwork Components (AMF, UPF, etc) have random IP addresses each time start my Corenetwork. So, I check the AMF IP address after the Corenetwork is up and update it in gnb.conf

#We first check the IP address of AMF using the following bash command
sudo docker inspect oai-amf | grep IPAddress
# now change the following in your gnb.conf 
amf_ip_address.ipv4 to the ip address observed in inspect command 
# change the subnet mask in NETWORK_INTERFACES->GNB_IPV4_ADDRESS_FOR_NG_AMF, NETWORK_INTERFACES-> GNB_IPV4_ADDRESS_FOR_NGU to 26
## TODO: In future, intead of manually changing the address, try to resolve by fixing the AMF ipaddress (check: /mydata/oai-cn5g/docker-compose/conf$ nano basic_nrf_config.yaml) 
