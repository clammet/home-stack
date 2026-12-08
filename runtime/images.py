"""Deployment contracts shared by the builder and standalone controller."""

# Dependencies from Immich v3.3.5's release compose file. Database majors must
# only change through an explicit migration, never by following a latest tag.
IMMICH_DATABASE = "ghcr.io/immich-app/postgres:14-vectorchord0.4.3-pgvectors0.2.0@sha256:bcf63357191b76a916ae5eb93464d65c07511da41e3bf7a8416db519b40b1c23"
IMMICH_REDIS = "docker.io/valkey/valkey:9@sha256:c123e3715db63d06d4ad6964884037aa0d5d4d703939b9929954112889708e1d"


OPENWISP_RELEASE_REPOSITORY = "ghcr.io/clammet/openwisp-container"
OPENWISP_ROLES = {"server": "nginx", "websocket": "websocket", "api": "api",
                  "celery": "dashboard", "celerybeat": "dashboard", "dashboard": "dashboard"}


def openwisp_application_images(app):
    repository = app["settings"].get("release_repository") or OPENWISP_RELEASE_REPOSITORY
    return {component: f"{repository}/{role}:latest" for component, role in OPENWISP_ROLES.items()}


def openwisp_release_version(versions):
    if not versions or not all(isinstance(version, str) and version for version in versions) or len(set(versions)) != 1:
        raise ValueError("OpenWISP application images must carry one matching release version")
    return versions[0]


def image_references(app):
    if app["kind"] == "openwisp":
        return {**openwisp_application_images(app),
                "redis": "docker.io/library/redis:7-alpine",
                "database": "docker.io/imresamu/postgis:15-3.4-alpine"}
    if app["kind"] != "immich":
        return {"server": app["image"]}
    settings = app["settings"]
    worker = settings["machine_learning_image"]
    if worker is None:
        prefix = "ghcr.io/immich-app/immich-server:"
        if not app["image"].startswith(prefix) or "@" in app["image"]:
            raise ValueError("Custom or digest-pinned Immich images require settings.machine_learning_image")
        worker = "ghcr.io/immich-app/immich-machine-learning:" + app["image"][len(prefix):]
    return {"server": app["image"], "machine-learning": worker,
            "database": settings["database_image"], "redis": settings["redis_image"]}


def deployment_name(app, component):
    return app["name"] + ("" if component == "server" else "-" + component)


def transmission_ports(app):
    return [f"{app['settings']['web_port']}:9091/tcp", "51413:51413/tcp", "51413:51413/udp"]


def jellyfin_ports(app):
    return [f"{app['settings']['web_port']}:8096/tcp"]
