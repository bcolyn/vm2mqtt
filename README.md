# vm2mqtt

VM2MQTT exposes Proxmox LXC containers and virtual machines, Portainer Docker Stacks or Arcane projects to MQTT via the
HomeAssistant MQTT Discovery protocol.

This enables you (or your family/housemates!) to start/stop VMs and containers via the familiar HomeAssistant user
interface, without granting them full access to the hypervisor or container management interface.

On top of that, you can use HomeAssistant Automations to start/stop services based on things like timing, presence
detection, physical buttons, ...

For me, this enables me to offer services (like private a Minecraft server) running in my homelab to my family members
without having those services eating resources 24/7.

## Binaries

Binaries are available on Docker Hub:
https://hub.docker.com/repository/docker/bennycolyn/vm2mqtt/general

To build and publish the image yourself, use the included `compose.yaml`:

```
docker compose build
docker compose push
```

To run it, put the environment variables below in a file named `local.env` next to `compose.yaml` and run
`docker compose up -d`.

## Environment Variables

### MQTT

| Name	     | Description	                       |
|-----------|------------------------------------|
| MQTT_HOST | Hostname of the Mosquitto instance |
| MQTT_USER | Mosquitto username                 |
| MQTT_PASS | Mosquitto password                 |

### Proxmox

| Name	               | Description	                                            |
|---------------------|---------------------------------------------------------|
| PROXMOX_HOST 	      | Proxmox hostname or IP                                  |
| PROXMOX_USER 	      | Proxmox Username                                        |
| PROXMOX_TOKEN_NAME  | Login token name                                        |
| PROXMOX_TOKEN_VALUE | Login token value                                       |
| PROXMOX_VMIDS       | Comma-separated list of vmids of the containers exposed |

For Proxmox login, configure a token and make sure it has the necessary permissions. The user must also have these
permissions, as proxmox ultimately applies the intersection of user and token permissions.

### Portainer

| Name	                | Description	                                                                               |
|----------------------|--------------------------------------------------------------------------------------------|
| PORTAINER_URL        | Url of the portainer manager                                                               |
| PORTAINER_TOKEN      | Authentication token                                                                       |
| PORTAINER_VERIFY_SSL | Enable/disable SSL cert verification, for use with the default self-signed portainer certs |

### Arcane

| Name              | Description                                                              |
|-------------------|--------------------------------------------------------------------------|
| ARCANE_URL        | Url of the Arcane manager, without `/api`                                |
| ARCANE_TOKEN      | Arcane API key                                                           |
| ARCANE_TAG        | Only projects with this tag are exposed, defaults to `vm2mqtt`           |
| ARCANE_VERIFY_SSL | Set to `false` to disable SSL cert verification, defaults to `true`      |

Requires Arcane v3 or later. Use the final URL (https if Arcane redirects to it), as redirects are not followed.

Tag the projects you want to expose in Arcane. Projects from all enabled environments the API key can access are
included. Adding or removing the tag is picked up automatically, a renamed project shows its new name after a restart.

The API key needs the permissions `environments:list`, `projects:list`, `projects:deploy` and `projects:down`.

Switching a project off is the equivalent of `docker compose down`: containers are removed, volumes are kept. A project
of which only some containers are running is shown as on.
