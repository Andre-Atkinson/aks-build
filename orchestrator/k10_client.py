"""Thin Kasten K10 helper built on the official Kubernetes Python client.

K10's policies, profiles, and actions are all plain Kubernetes custom
resources - so "automating K10" here means calling the Kubernetes API (via
the `kubernetes` package's CustomObjectsApi), not the K10 dashboard's
internal HTTP API. CRDs are K10's documented extension point; the
dashboard's HTTP API is not.

What's been verified against a real K10 9.0.2 install:
- The AKS-side backup+export flow (create_backup_export_policy + run_policy)
  completed end to end on a live cluster.
- There is no `ImportPolicy` or generic `ActionSet` kind. Cross-cluster
  import is `action: import` on the same `Policy` kind used for backup/
  export (config.kio.kasten.io/v1alpha1), with `importParameters`. On-demand
  triggering of any Policy is a `RunAction` (actions.kio.kasten.io/v1alpha1)
  referencing the Policy via `spec.subject`.
- `TransformSet` exists (config.kio.kasten.io/v1alpha1).
- `receiveString` can't be invented: an arbitrary string on the import side
  fails with "cipher: message authentication failed".

Not yet exercised on a live cluster (added with the 9.0.12 update):
- Reading the real `receiveString` back via the API (get_receive_string).
  K10 generates it on the export side and documents it as "automatically
  populated" on the ExportAction (https://docs.kasten.io/latest/api/actions.html);
  the policy controller also writes it into the Policy's export action, which
  is where other automation reads it from. An earlier version of this repo
  concluded the dashboard's "Show import details" was the only source - but
  that version re-patched the Policy's whole `actions` list on every run,
  which wiped the generated value it was looking for.
"""

from __future__ import annotations

import time

from kubernetes import client, config as kube_config

CONFIG_GROUP = "config.kio.kasten.io"
CONFIG_VERSION = "v1alpha1"
ACTIONS_GROUP = "actions.kio.kasten.io"
ACTIONS_VERSION = "v1alpha1"
APPS_GROUP = "apps.kio.kasten.io"
APPS_VERSION = "v1alpha1"
NAMESPACE = "kasten-io"

DASHBOARD_SERVICE_ACCOUNT = "k10-dashboard-admin"


class K10Client:
    def __init__(self, kube_config_path: str):
        api_client = kube_config.new_client_from_config(config_file=kube_config_path)
        self.custom = client.CustomObjectsApi(api_client)
        self.core = client.CoreV1Api(api_client)

    # -- generic CR helpers -------------------------------------------------

    def get_namespaced(self, group: str, version: str, plural: str, namespace: str, name: str):
        return self.custom.get_namespaced_custom_object(group, version, namespace, plural, name)

    def _get_or_none(self, group: str, version: str, plural: str, namespace: str, name: str):
        try:
            return self.get_namespaced(group, version, plural, namespace, name)
        except client.exceptions.ApiException as exc:
            if exc.status == 404:
                return None
            raise

    def apply_namespaced(self, group: str, version: str, plural: str, namespace: str, body: dict):
        """Create, or merge-patch if it exists. Note a JSON merge patch
        replaces lists wholesale - callers that own a list K10 also writes
        into (Policy.spec.actions) must carry K10's fields over themselves.
        """
        name = body["metadata"]["name"]
        if self._get_or_none(group, version, plural, namespace, name) is None:
            return self.custom.create_namespaced_custom_object(group, version, namespace, plural, body)
        return self.custom.patch_namespaced_custom_object(group, version, namespace, plural, name, body)

    def _wait_for_state(self, group: str, version: str, plural: str, name: str, timeout_seconds: int):
        deadline = time.time() + timeout_seconds
        while time.time() < deadline:
            obj = self.get_namespaced(group, version, plural, NAMESPACE, name)
            state = obj.get("status", {}).get("state")
            if state in ("Complete", "Failed"):
                return state, obj
            time.sleep(10)
        raise TimeoutError(f"{plural}/{name} did not finish within {timeout_seconds}s")

    # -- dashboard login -------------------------------------------------------

    def ensure_dashboard_service_account(self, name: str = DASHBOARD_SERVICE_ACCOUNT, namespace: str = NAMESPACE):
        """The ServiceAccount the dashboard's token-auth login uses. Its
        permissions come from the K10 chart itself: k8s/kasten-values.yaml
        lists it under auth.k10AdminUsers, so the chart binds it to K10's own
        k10-admin / k10-mc-admin ClusterRoles and k10-ns-admin Role - not
        cluster-admin. Idempotent.
        """
        try:
            self.core.create_namespaced_service_account(
                namespace, client.V1ServiceAccount(metadata=client.V1ObjectMeta(name=name))
            )
        except client.exceptions.ApiException as exc:
            if exc.status != 409:
                raise

    def create_dashboard_token(
        self,
        name: str = DASHBOARD_SERVICE_ACCOUNT,
        namespace: str = NAMESPACE,
        duration_seconds: int = 24 * 60 * 60,
    ) -> str:
        """Mint a fresh bearer token for the dashboard ServiceAccount (the
        TokenRequest API - equivalent of `kubectl create token`). Tokens are
        short-lived by design; call this again whenever one expires rather
        than persisting it.
        """
        # audiences=[] (not the default None) - the client model's setter
        # rejects None outright even though the API itself treats an empty/
        # absent audiences list as "default to the apiserver's own audience",
        # which is what `kubectl create token` relies on.
        token_request = client.AuthenticationV1TokenRequest(
            spec=client.V1TokenRequestSpec(audiences=[], expiration_seconds=duration_seconds)
        )
        resp = self.core.create_namespaced_service_account_token(name, namespace, token_request)
        return resp.status.token

    # -- profiles -------------------------------------------------------------

    def create_profile_azure_blob(
        self, name: str, storage_account: str, storage_key: str, container: str
    ):
        """Location Profile pointing at an Azure Blob container."""
        secret_name = f"{name}-secret"
        secret_body = client.V1Secret(
            metadata=client.V1ObjectMeta(name=secret_name, namespace=NAMESPACE),
            type="secrets.kanister.io/azure",
            string_data={
                "azure_storage_account_id": storage_account,
                "azure_storage_environment": "AzurePublicCloud",
                "azure_storage_key": storage_key,
            },
        )
        try:
            self.core.create_namespaced_secret(NAMESPACE, secret_body)
        except client.exceptions.ApiException as exc:
            if exc.status != 409:
                raise

        profile = {
            "apiVersion": f"{CONFIG_GROUP}/{CONFIG_VERSION}",
            "kind": "Profile",
            "metadata": {"name": name, "namespace": NAMESPACE},
            "spec": {
                "type": "Location",
                "locationSpec": {
                    "type": "ObjectStore",
                    "objectStore": {"name": container, "objectStoreType": "AZ"},
                    "credential": {
                        "secretType": "AzStorageAccount",
                        "secret": {
                            "apiVersion": "v1",
                            "kind": "secret",
                            "name": secret_name,
                            "namespace": NAMESPACE,
                        },
                    },
                },
            },
        }
        return self.apply_namespaced(CONFIG_GROUP, CONFIG_VERSION, "profiles", NAMESPACE, profile)

    # -- policies ---------------------------------------------------------

    def create_backup_export_policy(
        self,
        name: str,
        app_namespace: str,
        backup_profile_name: str,
        export_profile_name: str,
        schedule: str = "@daily",
    ):
        """Policy with separate backup and export actions (each action kind
        gets its own `<action>Parameters` sibling).

        K10 generates the export's `receiveString` (and a `migrationToken`
        Secret reference) and writes them into this Policy's export action.
        On a re-run they're carried over from the live object: the merge
        patch below replaces the whole `actions` list, and dropping them
        would make K10 pair the export with a new key - breaking any import
        policy already set up on the other cluster.
        """
        export_parameters = {
            "exportData": {"enabled": True},
            "profile": {"name": export_profile_name, "namespace": NAMESPACE},
        }
        existing = self._get_or_none(CONFIG_GROUP, CONFIG_VERSION, "policies", NAMESPACE, name)
        if existing:
            for action in existing.get("spec", {}).get("actions", []):
                if action.get("action") == "export":
                    for key in ("receiveString", "migrationToken"):
                        value = action.get("exportParameters", {}).get(key)
                        if value:
                            export_parameters[key] = value

        policy = {
            "apiVersion": f"{CONFIG_GROUP}/{CONFIG_VERSION}",
            "kind": "Policy",
            "metadata": {"name": name, "namespace": NAMESPACE},
            "spec": {
                "frequency": schedule,
                "retention": {"daily": 7},
                "selector": {
                    "matchExpressions": [
                        {
                            "key": "k10.kasten.io/appNamespace",
                            "operator": "In",
                            "values": [app_namespace],
                        }
                    ]
                },
                "actions": [
                    {
                        "action": "backup",
                        "backupParameters": {"profile": {"name": backup_profile_name, "namespace": NAMESPACE}},
                    },
                    {
                        "action": "export",
                        "exportParameters": export_parameters,
                    },
                ],
            },
        }
        return self.apply_namespaced(CONFIG_GROUP, CONFIG_VERSION, "policies", NAMESPACE, policy)

    def get_receive_string(self, policy_name: str, app_namespace: str, timeout_seconds: int = 300) -> str:
        """The export's pairing value for the destination cluster's import
        policy - what the dashboard shows under "Show import details".

        Checks the Policy's export action first (where the policy controller
        writes it), then the most recent ExportAction in the app namespace -
        the location Kasten's API docs document, where it's in `spec` today
        and slated to move to `status`. Call after the policy has run once.
        """
        deadline = time.time() + timeout_seconds
        while time.time() < deadline:
            policy = self.get_namespaced(CONFIG_GROUP, CONFIG_VERSION, "policies", NAMESPACE, policy_name)
            for action in policy.get("spec", {}).get("actions", []):
                if action.get("action") == "export":
                    value = action.get("exportParameters", {}).get("receiveString")
                    if value:
                        return value

            exports = self.custom.list_namespaced_custom_object(
                ACTIONS_GROUP, ACTIONS_VERSION, app_namespace, "exportactions"
            )["items"]
            for item in sorted(exports, key=lambda i: i["metadata"]["creationTimestamp"], reverse=True):
                value = item.get("spec", {}).get("receiveString") or item.get("status", {}).get("receiveString")
                if value:
                    return value
            time.sleep(5)
        raise TimeoutError(
            f"No receiveString on Policy {policy_name} or any ExportAction in {app_namespace} after "
            f"{timeout_seconds}s - fall back to the AKS dashboard's 'Show import details' on that policy"
        )

    def create_import_policy(
        self, name: str, import_profile_name: str, receive_string: str, schedule: str = "@daily"
    ):
        """Policy with an import action - the destination-cluster counterpart
        to create_backup_export_policy. `receive_string` must be the value
        K10 generated for the source policy's export (get_receive_string).
        """
        policy = {
            "apiVersion": f"{CONFIG_GROUP}/{CONFIG_VERSION}",
            "kind": "Policy",
            "metadata": {"name": name, "namespace": NAMESPACE},
            "spec": {
                "frequency": schedule,
                "actions": [
                    {
                        "action": "import",
                        "importParameters": {
                            "profile": {"name": import_profile_name, "namespace": NAMESPACE},
                            "receiveString": receive_string,
                        },
                    }
                ],
            },
        }
        return self.apply_namespaced(CONFIG_GROUP, CONFIG_VERSION, "policies", NAMESPACE, policy)

    # -- transform sets -----------------------------------------------------

    def create_transform_set(self, name: str, from_storage_class: str, to_storage_class: str):
        """TransformSet rewriting a PVC's storageClassName on restore."""
        transform_set = {
            "apiVersion": f"{CONFIG_GROUP}/{CONFIG_VERSION}",
            "kind": "TransformSet",
            "metadata": {"name": name, "namespace": NAMESPACE},
            "spec": {
                "comment": f"rewrite storageClassName {from_storage_class} -> {to_storage_class}",
                "transforms": [
                    {
                        "name": "rewrite-storage-class",
                        "subject": {"resource": "persistentvolumeclaims", "version": "v1"},
                        "json": [
                            {
                                "op": "replace",
                                "path": "/spec/storageClassName",
                                "value": to_storage_class,
                            }
                        ],
                    }
                ],
            },
        }
        return self.apply_namespaced(
            CONFIG_GROUP, CONFIG_VERSION, "transformsets", NAMESPACE, transform_set
        )

    # -- on-demand actions ----------------------------------------------------

    def wait_for_policy_valid(self, policy_name: str, timeout_seconds: int = 60):
        """Poll a Policy's own status until K10's controller finishes
        validating it. Without this, a RunAction created immediately after
        the Policy fails instantly with "Cannot execute action for an
        invalid policy" (seen on a real run).
        """
        deadline = time.time() + timeout_seconds
        while time.time() < deadline:
            policy = self.get_namespaced(CONFIG_GROUP, CONFIG_VERSION, "policies", NAMESPACE, policy_name)
            if policy.get("status", {}).get("validation") == "Success":
                return
            time.sleep(3)
        raise TimeoutError(f"Policy {policy_name} did not validate within {timeout_seconds}s")

    def run_policy(self, policy_name: str, timeout_seconds: int = 1800):
        """Create a RunAction to trigger a Policy immediately, and wait for it.

        Returns (state, restore_point_ref) - restore_point_ref is the
        {"name", "namespace"} of the RestorePoint created by a backup or
        import action, or None for actions that don't produce one.
        """
        self.wait_for_policy_valid(policy_name)
        run_action = {
            "apiVersion": f"{ACTIONS_GROUP}/{ACTIONS_VERSION}",
            "kind": "RunAction",
            "metadata": {"generateName": f"{policy_name}-run-", "namespace": NAMESPACE},
            "spec": {
                "subject": {
                    "apiVersion": f"{CONFIG_GROUP}/{CONFIG_VERSION}",
                    "kind": "Policy",
                    "name": policy_name,
                    "namespace": NAMESPACE,
                }
            },
        }
        created = self.custom.create_namespaced_custom_object(
            ACTIONS_GROUP, ACTIONS_VERSION, NAMESPACE, "runactions", run_action
        )
        name = created["metadata"]["name"]
        state, obj = self._wait_for_state(ACTIONS_GROUP, ACTIONS_VERSION, "runactions", name, timeout_seconds)
        return state, obj.get("status", {}).get("restorePoint")

    def latest_restore_point(self, app_name: str):
        """Most recent restore point for an app, by name - so failover_demo.py
        can tell you which one to pick in the dashboard.

        Lists RestorePointContents (cluster-scoped), not RestorePoints: on the
        import cluster the app's namespace doesn't exist until you restore it,
        and Kasten keeps restore points for a missing namespace only as
        RestorePointContents, labelled k10.kasten.io/appName
        (https://docs.kasten.io/latest/api/restorepoints.html).
        """
        items = self.custom.list_cluster_custom_object(
            APPS_GROUP, APPS_VERSION, "restorepointcontents",
            label_selector=f"k10.kasten.io/appName={app_name}",
        )["items"]
        if not items:
            return None
        return max(items, key=lambda item: item["metadata"]["creationTimestamp"])
