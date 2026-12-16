"""Explicit Account Factory creation. No account moves, access edits or implicit retry."""
import time

from factory_common import REGION, encode, read, require, save, sha, valid
from factory_cloud import aws, governance, identity


def validate(c):
    fields = dict(profile=r"[A-Za-z0-9_.-]{1,100}", region=REGION, account=r"[0-9]{12}",
                  ou=r"ou-[a-z0-9]{4,32}-[a-z0-9]{8,32}", email=r"[^\s@]+@[^\s@]+\.[^\s@]+",
                  first=r"[^\r\n]{1,64}", last=r"[^\r\n]{1,64}")
    fields["ssoEmail"] = fields["email"]
    require(isinstance(c, dict) and c.keys() == fields.keys(), "account_fields_required")
    for key, pattern in fields.items():
        require(valid(pattern, c[key]), "invalid_" + key)
    return c


def enrolled(zone, target):
    return any(row["target"] == target and row["name"] == "AWSControlTowerBaseline" and
               row["status"] == "SUCCEEDED" and row["inheritance_drift"] == "IN_SYNC"
               for row in zone["baselines"] or [])


def parameters(name, c, unit):
    return dict(AccountName=name, ManagedOrganizationalUnit=unit, AccountEmail=c["email"],
                SSOUserEmail=c["ssoEmail"], SSOUserFirstName=c["first"], SSOUserLastName=c["last"])


def plan(path, c):
    identity(c)
    org = aws(c, "organizations", "describe-organization")["Organization"]
    require(org["MasterAccountId"] == c["account"], "management_account_required")
    accounts = aws(c, "organizations", "list-accounts")["Accounts"]
    require(not any(a["Name"].lower() == path.name or a["Email"].lower() == c["email"].lower()
                    for a in accounts), "account_or_email_already_in_use")
    zone = governance(c)
    require(zone["landing_zone"] and zone["landing_zone"]["status"] == "ACTIVE"
            and enrolled(zone, c["ou"]), "verify_ou_enrollment")
    products = aws(c, "servicecatalog", "search-products-as-admin")["ProductViewDetails"]
    ids = [x["ProductViewSummary"]["ProductId"] for x in products
           if x["ProductViewSummary"]["Name"] == "AWS Control Tower Account Factory"]
    require(len(ids) == 1, "select_account_factory_in_service_catalog")
    p = ids[0]
    product = aws(c, "servicecatalog", "describe-product", "--id", p)
    artifacts = [a["Id"] for a in product["ProvisioningArtifacts"] if a.get("Guidance") != "DEPRECATED"]
    paths = aws(c, "servicecatalog", "list-launch-paths", "--product-id", p)["LaunchPathSummaries"]
    require(len(artifacts) == len(paths) == 1, "select_artifact_and_path_in_service_catalog")
    args = ["--product-id", p, "--path-id", paths[0]["Id"], "--provisioning-artifact-id", artifacts[0]]
    schema = aws(c, "servicecatalog", "describe-provisioning-parameters", *args)["ProvisioningArtifactParameters"]
    fields = {f["ParameterKey"]: f for f in schema}
    allowed = fields["ManagedOrganizationalUnit"]["ParameterConstraints"]["AllowedValues"]
    units = [x for x in allowed if x.endswith("(" + c["ou"] + ")")]
    require(len(units) == 1, "account_factory_ou_unavailable")
    values = parameters(path.name, c, units[0])
    require(fields.keys() == values.keys(), "review_account_factory_parameters")
    proposal = dict(kind="account", config=sha(encode(c)), account=c["account"], region=c["region"],
                    name=path.name, organization=org["Id"], parameters=values, catalog=args,
                    effect="Create a persistent AWS account with SSO administrator access and ongoing governance costs.")
    return dict(proposal, plan_sha256=sha(encode(proposal)))


def request_token(digest):
    # Control Tower prepends the management account ID and a dash. The combined limit is 64.
    return "mw-" + digest[:40]


def create(path, c, approved):
    # Keep the same token across lost acknowledgements, including before the account becomes visible.
    intent = path / "intent.json"
    token = approved["plan_sha256"]
    key = request_token(token)
    identity(c)
    if intent.exists():
        prior = read(intent)
        require(prior["plan_sha256"] == token, "reconcile_account_request")
        if "record" in prior:
            return prior
        require(prior.get("request_token") == key, "reconcile_account_request")
    else:
        require(plan(path, c) == approved, "plan_changed")
        save(intent, dict(plan_sha256=token, request_token=key))
    values = [{"Key": k, "Value": v} for k, v in approved["parameters"].items()]
    result = aws(c, "servicecatalog", "provision-product", *approved["catalog"],
                 "--provisioned-product-name", path.name, "--provision-token", key,
                 "--provisioning-parameters", encode(values).decode())
    detail = result["RecordDetail"]
    receipt = dict(plan_sha256=token, request_token=key, record=detail["RecordId"], product=detail["ProvisionedProductId"])
    save(intent, receipt)
    return receipt


def status(path, c):
    identity(c)
    receipt = read(path / "intent.json")
    require(receipt.get("record"), "reconcile_account_request")
    product = aws(c, "servicecatalog", "describe-provisioned-product", "--id",
                  receipt["product"])["ProvisionedProductDetail"]
    record = product.get("LastRecordId") or receipt["record"]
    report = aws(c, "servicecatalog", "describe-record", "--id", record)
    detail = report["RecordDetail"]
    require(detail["ProvisionedProductName"] == path.name and detail["ProvisionedProductId"] == receipt["product"],
            "product_mismatch")
    result = dict(name=path.name, status=detail["Status"], product_status=product["Status"], record=record,
                  enrolled=False, observed=int(time.time()))
    # A failed catalog request can still create a billable account. Verify membership independently.
    rows = aws(c, "organizations", "list-accounts")["Accounts"]
    matches = [a for a in rows if a["Name"] == path.name and a["Email"].lower() == c["email"].lower()]
    outputs = {r["OutputValue"] for r in report.get("RecordOutputs", []) if r["OutputKey"] == "AccountId"}
    require(len(matches) <= 1 and (not outputs or outputs == {a["Id"] for a in matches}), "account_mismatch")
    if matches:
        member, = matches
        account = member["Id"]
        parents = aws(c, "organizations", "list-parents", "--child-id", account)["Parents"]
        parent = parents[0]["Id"] if len(parents) == 1 else None
        state = member.get("State", member.get("Status"))
        result.update(account=account, state=state, parent=parent, expected_parent=c["ou"],
                      enrolled=state == "ACTIVE" and parent == c["ou"] and enrolled(governance(c), account))
    return result
