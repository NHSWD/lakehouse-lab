from tests.e2e import walkthrough_redact as r

ENV = {"KEYCLOAK_PERSONA_PASSWORD_ANALYST": "s3cretvalue", "KEYCLOAK_REALM": "lakehouse", "SHORT_KEY": "abc"}
SECRETS = r.secret_values(ENV)
JWT = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJhbmFseXN0In0.c2ln"


def test_only_secret_named_values_of_some_length_count():
    assert SECRETS == ["s3cretvalue"]


def test_secrets_and_tokens_are_masked_and_counted():
    text = f"password=s3cretvalue token {JWT}"
    assert r.leaks(text, SECRETS) == 2
    clean = r.redact(text, SECRETS, home="/home/someone")
    assert clean == f"password={r.MASK} token {r.MASK}"
    assert r.leaks(clean, SECRETS) == 0


def test_checkout_and_home_paths_are_removed():
    text = (
        "env /home/someone/code/lakehouse-lab/.env built /home/someone/code/lakehouse-lab-wt/a-b/deploy and "
        "/home/someone/.minikube"
    )
    clean = "env lakehouse-lab/.env built lakehouse-lab/deploy and ~/.minikube"
    assert r.redact(text, [], home="/home/someone") == clean


def test_a_cut_off_checkout_path_is_removed_too():
    text = 'omeone/code/lakehouse-lab-wt/a-b/governance/check_audit.py", line 59'
    assert r.redact(text, [], home="/home/someone") == 'lakehouse-lab/governance/check_audit.py", line 59'
