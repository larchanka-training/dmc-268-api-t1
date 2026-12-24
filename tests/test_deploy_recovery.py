"""Деплой после сбоя: восстановление состояния OpenTofu и сверка вершины develop.

`recover-state.sh` срабатывает раз в долгое время и именно тогда, когда всё
уже сломано, — узнавать о его поломке деплоем нельзя. Поэтому он гоняется
настоящим bash с подложными `tofu`, `aws`, `timeout` и туннелем, а вход —
настоящий: `tests/fixtures/deploy/errored-tfstate.json` (`errored.tfstate`; `*.tfstate` в .gitignore) и `tflock.json` — то, что
OpenTofu 1.13.2 оставил на docker:29-dind, когда RustFS 1.0.3 остановили
посреди apply (serial и lineage — из прогона, ресурсы убраны). `Who` блокировки
тест подставляет свой: скрипт снимает блокировку этого раннера и мёртвую — другого
раннера, но не ручного запуска.

Туннель, его сторож и `check-tip.sh` — тоже настоящим bash с подложными `curl`,
`ssh`, `pkill` и `gh`.
"""

import json
import os
import re
import socket
import subprocess
from pathlib import Path

import pytest
import yaml

FIXTURES = Path("tests/fixtures/deploy")
SCRIPTS = Path(".github/scripts")
DEPLOY_WORKFLOW = Path(".github/workflows/deploy.yml")
LOCK_ID = "7313173c-96ec-0c6e-cb77-92fab8b342c6"

# Подложный tofu: вызовы — в журнал, `state push` падает, если велит тест;
# `state pull` отдаёт состояние хранилища из файла PULL. Вне infra/ — каталог
# расшифровки errored.tfstate: `init` требует копии encryption.tf и
# .terraform.lock.hcl (без lock-файла настоящий init пошёл бы в реестр;
# DECRYPT_EXIT — фраза не та), `state pull` отдаёт DECRYPTED или сам файл —
# так OpenTofu расшифровывает его local-бэкендом.
FAKE_TOFU = """#!/usr/bin/env bash
echo "tofu $*" >> "$CALLS"
if [ "$1" != -chdir=infra ]; then
  d="${1#-chdir=}"
  case "$*" in
    *" init "*)
      [ -e "$d/encryption.tf" ] && [ -e "$d/.terraform.lock.hcl" ] || exit 1
      cp "$d/.terraform.lock.hcl" "$CALLS.lock"
      exit "${DECRYPT_EXIT:-0}" ;;
    *"state pull"*) cat "${DECRYPTED:-$d/terraform.tfstate}"; exit 0 ;;
  esac
  exit 1
fi
case "$*" in
  *"state pull"*) cat "$PULL"; exit "${PULL_EXIT:-0}" ;;
  *"state push"*) exit "${PUSH_EXIT:-0}" ;;
  *force-unlock*) exit "${UNLOCK_EXIT:-0}" ;;
esac
"""

# Подложный aws: get-object кладёт блокировку из LOCK_JSON или отвечает, как
# S3 без объекта; AWS_FAIL — хранилище ответило ошибкой.
FAKE_AWS = """#!/usr/bin/env bash
echo "aws $*" >> "$CALLS"
if [ -n "${AWS_FAIL:-}" ]; then echo "$AWS_FAIL" >&2; exit 255; fi
out="${!#}"
if [ -n "${LOCK_JSON:-}" ]; then cp "$LOCK_JSON" "$out"; exit 0; fi
echo "An error occurred (NoSuchKey) when calling the GetObject operation: The specified key does not exist." >&2
exit 255
"""

# coreutils timeout на macOS нет: подложный пишет вызов и запускает команду.
FAKE_TIMEOUT = """#!/usr/bin/env bash
echo "timeout $1" >> "$CALLS"
shift
exec "$@"
"""

FAKE_TUNNEL = """#!/usr/bin/env bash
echo "tunnel $* wait=${S3_TUNNEL_WAIT:-}" >> "$CALLS"
exit "${TUNNEL_EXIT:-0}"
"""


def write_bin(tmp_path: Path, **bodies: str) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name, body in bodies.items():
        path = bin_dir / name
        path.write_text(body)
        path.chmod(0o755)
    return bin_dir


KEY = "пароль-хранилища"
ERRORED = json.loads((FIXTURES / "errored-tfstate.json").read_text())


def own_lock(tmp_path: Path, who: str | None = None, operation: str | None = None) -> Path:
    """Блокировка из фикстуры с Who этого раннера (или заданным)."""
    me = f"{subprocess.check_output(['id', '-un'], text=True).strip()}@{socket.gethostname()}"
    info = json.loads((FIXTURES / "tflock.json").read_text())
    info["Who"] = who or me
    if operation:
        info["Operation"] = operation
    path = tmp_path / "lock.json"
    path.write_text(json.dumps(info))
    return path


def remote_state(tmp_path: Path, serial: int, **changes: object) -> Path:
    """Состояние в хранилище — фикстура с другим serial (и полями), как его отдаёт `tofu state pull`."""
    path = tmp_path / f"remote-{serial}-{len(changes)}.json"
    path.write_text(json.dumps({**ERRORED, "serial": serial, **changes}, indent=2))
    return path


def recover(
    tmp_path: Path,
    *,
    errored: bool = True,
    init: bool = True,
    lock_file: bool = True,
    endpoint: str = "http://127.0.0.1:9000",
    **env: str,
) -> tuple[subprocess.CompletedProcess[str], dict[str, str], Path]:
    """Прогнать recover-state.sh в копии infra/; вернуть результат, итог для summary и корень.

    В хранилище по умолчанию — состояние на serial старше несохранённого: так
    оставляет его оборванная запись (serial растёт до неё, `internal/states/remote`).
    """
    root = tmp_path / "repo"
    (root / "infra").mkdir(parents=True, exist_ok=True)
    if "PULL" not in env:
        env["PULL"] = str(remote_state(tmp_path, ERRORED["serial"] - 1))
    env.setdefault("STATE_BACKUP_KEY", KEY)
    if init:
        (root / "infra" / ".terraform").mkdir(exist_ok=True)
        backend = {"backend": {"type": "s3", "config": {
            "bucket": "dmc268-tfstate", "key": "api/terraform.tfstate",
            "endpoints": {"s3": endpoint},
        }}}
        (root / "infra" / ".terraform" / "terraform.tfstate").write_text(json.dumps(backend))
    (root / "infra" / "encryption.tf").write_text(Path("infra/encryption.tf").read_text())
    if lock_file:
        (root / "infra" / ".terraform.lock.hcl").write_text(Path("infra/.terraform.lock.hcl").read_text())
    if errored:
        (root / "infra" / "errored.tfstate").write_text(env.pop("ERRORED_TEXT", "") or (FIXTURES / "errored-tfstate.json").read_text())
    tmp = tmp_path / "tmp"
    tmp.mkdir(exist_ok=True)
    bin_dir = write_bin(tmp_path, tofu=FAKE_TOFU, aws=FAKE_AWS, timeout=FAKE_TIMEOUT)
    tunnel = write_bin(tmp_path, tunnel=FAKE_TUNNEL) / "tunnel"
    report = tmp_path / "report"
    result = subprocess.run(
        ["bash", str((SCRIPTS / "deploy" / "recover-state.sh").resolve())],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
        env={
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "REPORT_DIR": str(report),
            "CALLS": str(tmp_path / "calls"),
            "S3_TUNNEL": str(tunnel),
            # Временные файлы скрипта — здесь: тест проверяет, что открытое состояние не осталось.
            "TMPDIR": str(tmp),
            **env,
        },
    )
    pairs = dict(line.split("=", 1) for line in (report / "state-recovery").read_text().splitlines())
    return result, pairs, root


def calls(tmp_path: Path) -> list[str]:
    path = tmp_path / "calls"
    return path.read_text().splitlines() if path.exists() else []


PLAIN = "<открытое errored.tfstate>"


def tofu_calls(tmp_path: Path) -> list[str]:
    """Вызовы tofu в infra/; путь расшифрованного файла — временный, вместо него PLAIN."""
    return [
        re.sub(r"\S+/errored\.tfstate$", PLAIN, c)
        for c in calls(tmp_path)
        if c.startswith("tofu -chdir=infra ")
    ]


def decrypt_calls(tmp_path: Path) -> list[str]:
    """Вызовы tofu в каталоге расшифровки, без самого временного пути."""
    return [
        re.sub(r"-chdir=\S+", "-chdir=<расшифровка>", c)
        for c in calls(tmp_path)
        if c.startswith("tofu ") and not c.startswith("tofu -chdir=infra ")
    ]


# --- восстановление состояния -----------------------------------------------


def test_recovery_pushes_the_errored_state_under_its_lock_then_unlocks(tmp_path: Path) -> None:
    result, pairs, root = recover(tmp_path, LOCK_JSON=str(own_lock(tmp_path)))

    assert result.returncode == 0, result.stdout + result.stderr
    assert tofu_calls(tmp_path) == [
        "tofu -chdir=infra state pull",
        f"tofu -chdir=infra state push -no-color -lock=false {PLAIN}",
        f"tofu -chdir=infra force-unlock -no-color -force {LOCK_ID}",
    ]
    assert pairs == {"lock": LOCK_ID, "serial": "4", "result": "restored"}
    assert not (root / "infra" / "errored.tfstate").exists(), "в файле состояния пароли: записан — убрать"
    assert not (tmp_path / "report" / "errored.tfstate.enc").exists(), "записано — копия для артефакта не нужна"


def test_recovery_reopens_the_tunnel_and_reads_the_lock_next_to_the_state(tmp_path: Path) -> None:
    recover(tmp_path, LOCK_JSON=str(own_lock(tmp_path)))

    log = calls(tmp_path)
    assert log[0] == "tunnel 9000 wait=120"
    get = next(c for c in log if c.startswith("aws "))
    assert "--endpoint-url http://127.0.0.1:9000 s3api get-object" in get
    assert "--bucket dmc268-tfstate --key api/terraform.tfstate.tflock" in get


def test_recovery_without_a_lock_takes_one_for_the_push(tmp_path: Path) -> None:
    """Блокировка снялась, а запись — нет: push берёт блокировку, как обычно."""
    result, pairs, _ = recover(tmp_path)

    assert result.returncode == 0, result.stdout + result.stderr
    assert tofu_calls(tmp_path) == [
        "tofu -chdir=infra state pull",
        f"tofu -chdir=infra state push -no-color -lock-timeout=2m {PLAIN}",
    ]
    assert pairs == {"serial": "4", "result": "restored"}


def test_recovery_releases_a_lock_left_without_errored_state(tmp_path: Path) -> None:
    """Состояние записалось, связь пропала до снятия блокировки."""
    result, pairs, _ = recover(tmp_path, errored=False, LOCK_JSON=str(own_lock(tmp_path)))

    assert result.returncode == 0, result.stdout + result.stderr
    assert tofu_calls(tmp_path) == [f"tofu -chdir=infra force-unlock -no-color -force {LOCK_ID}"]
    assert pairs == {"lock": LOCK_ID, "result": "unlocked"}


def test_recovery_with_nothing_left_changes_nothing(tmp_path: Path) -> None:
    result, pairs, _ = recover(tmp_path, errored=False)

    assert result.returncode == 0, result.stdout + result.stderr
    assert tofu_calls(tmp_path) == []
    assert pairs == {"result": "none"}


def test_recovery_leaves_a_foreign_lock_alone_when_nothing_is_unsaved(tmp_path: Path) -> None:
    """План упал, не дождавшись чужой блокировки: этот запуск ничего не сломал."""
    result, pairs, _ = recover(tmp_path, errored=False, LOCK_JSON=str(own_lock(tmp_path, who="dev@laptop")))

    assert result.returncode == 0, result.stdout + result.stderr
    assert tofu_calls(tmp_path) == []
    assert pairs == {"lock": LOCK_ID, "who": "dev@laptop", "result": "foreign"}


def test_recovery_never_touches_a_lock_of_another_run(tmp_path: Path) -> None:
    result, pairs, root = recover(tmp_path, LOCK_JSON=str(own_lock(tmp_path, who="runner@other-vm")))

    assert result.returncode == 1
    assert tofu_calls(tmp_path) == []
    assert pairs["result"] == "failed"
    assert "runner@other-vm" in pairs["reason"]
    assert "::error::состояние OpenTofu не восстановлено" in result.stdout
    assert (root / "infra" / "errored.tfstate").exists()


def test_recovery_keeps_the_lock_when_the_push_is_refused(tmp_path: Path) -> None:
    """state push без -force отказывает на более новом состоянии: блокировку тогда не снимаем."""
    result, pairs, root = recover(tmp_path, LOCK_JSON=str(own_lock(tmp_path)), PUSH_EXIT="1")

    assert result.returncode == 1
    assert not any("force-unlock" in c for c in tofu_calls(tmp_path))
    assert all("-force " not in c for c in tofu_calls(tmp_path) if "state push" in c)
    assert pairs["result"] == "failed"
    assert (root / "infra" / "errored.tfstate").exists()


def test_recovery_reports_a_lock_that_did_not_release(tmp_path: Path) -> None:
    """Состояние уже записано и файл удалён, а блокировка не снялась: это всё равно сбой."""
    result, pairs, root = recover(tmp_path, LOCK_JSON=str(own_lock(tmp_path)), UNLOCK_EXIT="1")

    assert result.returncode == 1
    assert pairs["result"] == "failed"
    assert pairs["reason"] == f"блокировка {LOCK_ID} не снялась"
    assert pairs["serial"] == "4"
    assert not (root / "infra" / "errored.tfstate").exists()


@pytest.mark.parametrize(
    ("serial", "changes"),
    [
        (4, {"resources": [{"mode": "managed", "type": "docker_container", "name": "api"}]}),
        (5, {}),
        (3, {"lineage": "00000000-0000-0000-0000-000000000000"}),
    ],
    ids=["тот же serial, другое содержимое", "serial новее", "другая линия"],
)
def test_recovery_does_not_overwrite_a_state_written_after_ours(
    tmp_path: Path, serial: int, changes: dict[str, object]
) -> None:
    """Оборванная запись оставляет в хранилище serial меньше нашего. Тот же serial с другим
    содержимым — чужая запись: `state push` без `-force` её перетёр бы, поэтому сверяем сами."""
    remote = remote_state(tmp_path, serial, **changes)
    result, pairs, root = recover(tmp_path, LOCK_JSON=str(own_lock(tmp_path)), PULL=str(remote))

    assert result.returncode == 1
    assert tofu_calls(tmp_path) == ["tofu -chdir=infra state pull"]
    assert pairs["result"] == "failed"
    assert "хранилище" in pairs["reason"]
    assert (root / "infra" / "errored.tfstate").exists()


def test_recovery_takes_a_state_that_reached_the_storage_for_written(tmp_path: Path) -> None:
    """Хранилище записало, а ответ не дошёл: в нём ровно наше состояние — писать нечего, блокировку снять."""
    remote = remote_state(tmp_path, ERRORED["serial"])
    result, pairs, root = recover(tmp_path, LOCK_JSON=str(own_lock(tmp_path)), PULL=str(remote))

    assert result.returncode == 0, result.stdout + result.stderr
    assert tofu_calls(tmp_path) == [
        "tofu -chdir=infra state pull",
        f"tofu -chdir=infra force-unlock -no-color -force {LOCK_ID}",
    ]
    assert pairs["result"] == "restored"
    assert not (root / "infra" / "errored.tfstate").exists()


def test_recovery_does_not_push_when_the_storage_state_is_unreadable(tmp_path: Path) -> None:
    result, pairs, _ = recover(tmp_path, LOCK_JSON=str(own_lock(tmp_path)), PULL_EXIT="1")

    assert result.returncode == 1
    assert not any("state push" in c for c in tofu_calls(tmp_path))
    assert pairs["result"] == "failed"


# --- зашифрованное состояние (infra/encryption.tf, #147) ----------------------

# Так OpenTofu 1.13 пишет зашифрованное состояние: serial и lineage открыты,
# ресурсов в файле нет — сверять и писать можно только расшифрованное.
ENVELOPE = json.dumps({
    "serial": ERRORED["serial"],
    "lineage": ERRORED["lineage"],
    "meta": {"key_provider.pbkdf2.main": "e30="},
    "encrypted_data": "AAAA",
    "encryption_version": "v0",
})


def test_recovery_decrypts_the_errored_state_before_pushing_it(tmp_path: Path) -> None:
    """`state push` зашифрованный файл не читает: пишется расшифрованный, хранилище шифрует его снова."""
    decrypted = tmp_path / "decrypted.json"
    decrypted.write_text((FIXTURES / "errored-tfstate.json").read_text())
    result, pairs, root = recover(
        tmp_path, LOCK_JSON=str(own_lock(tmp_path)), ERRORED_TEXT=ENVELOPE, DECRYPTED=str(decrypted)
    )

    assert result.returncode == 0, result.stdout + result.stderr
    # Провайдер — из infra/ раннера, а не из реестра: медленный реестр не
    # должен ронять восстановление под видом неверной фразы.
    providers = root.resolve() / "infra" / ".terraform" / "providers"
    assert decrypt_calls(tmp_path) == [
        f"tofu -chdir=<расшифровка> init -input=false -plugin-dir={providers} -no-color",
        "tofu -chdir=<расшифровка> state pull",
    ]
    # Версия и хеши провайдера — из lock-файла infra/.
    assert (tmp_path / "calls.lock").read_text() == Path("infra/.terraform.lock.hcl").read_text()
    assert tofu_calls(tmp_path)[1] == f"tofu -chdir=infra state push -no-color -lock=false {PLAIN}"
    assert pairs["result"] == "restored"
    assert not (root / "infra" / "errored.tfstate").exists()
    assert list((tmp_path / "tmp").iterdir()) == [], "открытое состояние с паролями не остаётся на раннере"


def test_recovery_compares_the_decrypted_state_with_the_storage(tmp_path: Path) -> None:
    """У зашифрованного файла нет ресурсов: «запись дошла» видно только по расшифрованному."""
    decrypted = tmp_path / "decrypted.json"
    decrypted.write_text((FIXTURES / "errored-tfstate.json").read_text())
    remote = remote_state(tmp_path, ERRORED["serial"])
    result, pairs, _ = recover(
        tmp_path, LOCK_JSON=str(own_lock(tmp_path)), PULL=str(remote),
        ERRORED_TEXT=ENVELOPE, DECRYPTED=str(decrypted),
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert not any("state push" in c for c in tofu_calls(tmp_path))
    assert pairs["result"] == "restored"


def test_recovery_without_the_passphrase_keeps_the_lock_and_the_copy(tmp_path: Path) -> None:
    """Не расшифровать — не писать: блокировка остаётся, копия для артефакта — тоже."""
    result, pairs, root = recover(
        tmp_path, LOCK_JSON=str(own_lock(tmp_path)), ERRORED_TEXT=ENVELOPE, DECRYPT_EXIT="1"
    )

    assert result.returncode == 1
    assert tofu_calls(tmp_path) == []
    assert pairs["result"] == "failed"
    assert "TF_VAR_state_passphrase" in pairs["reason"]
    assert (root / "infra" / "errored.tfstate").exists()
    assert (tmp_path / "report" / "errored.tfstate.enc").exists()
    assert list((tmp_path / "tmp").iterdir()) == []


def test_recovery_without_the_provider_lock_file_does_not_go_to_the_registry(tmp_path: Path) -> None:
    """Без lock-файла init расшифровки пошёл бы в реестр: не скопировать — не восстанавливать."""
    result, pairs, root = recover(
        tmp_path, LOCK_JSON=str(own_lock(tmp_path)), ERRORED_TEXT=ENVELOPE, lock_file=False
    )

    assert result.returncode == 1
    assert decrypt_calls(tmp_path) == []
    assert "не скопировать для расшифровки" in pairs["reason"]
    assert (root / "infra" / "errored.tfstate").exists()
    assert list((tmp_path / "tmp").iterdir()) == []


def test_recovery_step_gets_the_state_passphrase() -> None:
    """Расшифровке нужна фраза: шаг восстановления не берёт её из общего якоря переменных."""
    workflow = yaml.safe_load(DEPLOY_WORKFLOW.read_text())
    steps = {s.get("id"): s for s in workflow["jobs"]["deploy"]["steps"]}
    for step in ("recover", "migrate", "infra", "plan", "apply"):
        assert steps[step]["env"]["TF_VAR_state_passphrase"] == "${{ secrets.STATE_PASSPHRASE_DMC268_T1 }}", step


def test_the_stand_builds_and_applies_the_plan_with_incremental_review() -> None:
    """Флаг — у всех трёх шагов OpenTofu: иначе apply разошёлся бы с проверенным планом."""
    workflow = yaml.safe_load(DEPLOY_WORKFLOW.read_text())
    steps = {s.get("id"): s for s in workflow["jobs"]["deploy"]["steps"]}
    for step in ("infra", "plan", "apply"):
        assert steps[step]["env"]["TF_VAR_incremental_review_enabled"] == "true", step


def decrypt(path: Path, key: str) -> str:
    return subprocess.run(
        ["openssl", "enc", "-d", "-aes-256-cbc", "-pbkdf2", "-iter", "600000", "-pass", "env:KEY", "-in", str(path)],
        capture_output=True, text=True, check=True, env={**os.environ, "KEY": key},
    ).stdout


def test_recovery_keeps_an_encrypted_copy_of_an_unsaved_state(tmp_path: Path) -> None:
    """Раннер исчезает вместе с `errored.tfstate`; копия для артефакта — только зашифрованная: в ней пароли."""
    result, _, _ = recover(tmp_path, LOCK_JSON=str(own_lock(tmp_path)), PUSH_EXIT="1")

    assert result.returncode == 1
    copy = tmp_path / "report" / "errored.tfstate.enc"
    assert ERRORED["lineage"].encode() not in copy.read_bytes()
    assert json.loads(decrypt(copy, KEY)) == ERRORED
    assert [p.name for p in (tmp_path / "report").iterdir() if "tfstate" in p.name] == ["errored.tfstate.enc"]


def test_recovery_without_a_key_keeps_no_copy(tmp_path: Path) -> None:
    result, _, _ = recover(tmp_path, LOCK_JSON=str(own_lock(tmp_path)), PUSH_EXIT="1", STATE_BACKUP_KEY="")

    assert result.returncode == 1
    assert not any("tfstate" in p.name for p in (tmp_path / "report").iterdir())
    assert "::warning::" in result.stdout


@pytest.mark.parametrize(
    ("operation", "annotation"),
    [("OperationTypeApply", "::warning::"), ("OperationTypePlan", "::notice::")],
)
def test_recovery_releases_a_dead_lock_of_an_earlier_deploy(tmp_path: Path, operation: str, annotation: str) -> None:
    """Деплои идут по одному (concurrency `deploy`): блокировка другого раннера — запуска, который
    уже кончился. Не снять — каждый следующий деплой упрётся в неё."""
    lock = own_lock(tmp_path, who="runner@runnervm-dead", operation=operation)
    result, pairs, _ = recover(tmp_path, errored=False, LOCK_JSON=str(lock))

    assert result.returncode == 0, result.stdout + result.stderr
    assert tofu_calls(tmp_path) == [f"tofu -chdir=infra force-unlock -no-color -force {LOCK_ID}"]
    assert pairs == {
        "lock": LOCK_ID, "who": "runner@runnervm-dead", "operation": operation,
        "created": "2026-10-25T14:20:26.952606709Z", "result": "released",
    }
    assert f"{annotation}блокировка {LOCK_ID}" in result.stdout
    if operation == "OperationTypeApply":
        assert "infra/README.md" in result.stdout


def test_recovery_after_an_interrupted_apply_does_not_claim_the_state_was_saved(tmp_path: Path) -> None:
    """Отмена или таймаут job'а: tofu убит, `errored.tfstate` не пишется — записалось ли состояние, неизвестно."""
    lock = own_lock(tmp_path)
    result, pairs, _ = recover(tmp_path, errored=False, LOCK_JSON=str(lock), INTERRUPTED="true")

    assert result.returncode == 0, result.stdout + result.stderr
    assert tofu_calls(tmp_path) == [f"tofu -chdir=infra force-unlock -no-color -force {LOCK_ID}"]
    assert pairs["result"] == "released"
    assert "::warning::" in result.stdout


def test_recovery_needs_a_port_in_the_storage_address(tmp_path: Path) -> None:
    result, pairs, _ = recover(tmp_path, endpoint="http://127.0.0.1")

    assert result.returncode == 1
    assert calls(tmp_path) == []
    assert pairs["reason"] == "в адресе хранилища http://127.0.0.1 нет порта"


def test_recovery_waits_for_a_hung_storage_longer_than_a_plain_tunnel(tmp_path: Path) -> None:
    """Ответа хранилища ждёт туннель (#211) — сколько велит RECOVER_WAIT, по умолчанию 120 с."""
    recover(tmp_path, RECOVER_WAIT="300", LOCK_JSON=str(own_lock(tmp_path)))

    assert calls(tmp_path)[0] == "tunnel 9000 wait=300"


def test_recovery_does_not_guess_on_a_storage_error(tmp_path: Path) -> None:
    result, pairs, _ = recover(tmp_path, AWS_FAIL="Could not connect to the endpoint URL")

    assert result.returncode == 1
    assert tofu_calls(tmp_path) == []
    assert "блокировку не прочитать" in pairs["reason"]


def test_recovery_reports_a_failed_tunnel(tmp_path: Path) -> None:
    result, pairs, _ = recover(tmp_path, TUNNEL_EXIT="1")

    assert result.returncode == 1
    assert tofu_calls(tmp_path) == []
    assert pairs["reason"] == "туннель не открылся или хранилище не ответило за 120 с"


def test_recovery_before_init_has_nothing_to_restore(tmp_path: Path) -> None:
    result, pairs, _ = recover(tmp_path, errored=False, init=False)

    assert result.returncode == 0, result.stdout + result.stderr
    assert calls(tmp_path) == []
    assert pairs == {"result": "none"}


def test_recovery_runs_store_commands_under_a_timeout(tmp_path: Path) -> None:
    """Зависшее хранилище не должно держать и сам шаг восстановления."""
    recover(tmp_path, LOCK_JSON=str(own_lock(tmp_path)))

    timeouts = [c for c in calls(tmp_path) if c.startswith("timeout ")]
    # init и pull расшифровки, pull и push хранилища, unlock, get-object блокировки.
    assert len(timeouts) == 6, calls(tmp_path)


def test_manual_recovery_instruction_exists() -> None:
    """::error:: и summary отсылают к разделу README — он должен быть."""
    readme = Path("infra/README.md").read_text()
    assert "### Если деплой упал посреди apply" in readme
    section = readme.split("### Если деплой упал посреди apply", 1)[1]
    for command in ("tofu force-unlock", "tofu state push", ".tflock"):
        assert command in section, command


# --- сторож туннеля -----------------------------------------------------------

# Подложный curl: коды по очереди из CURL_CODES, последний повторяется.
QUEUE_CURL = """#!/usr/bin/env bash
n=$(( $(cat "$COUNT" 2>/dev/null || echo 0) + 1 )); echo "$n" > "$COUNT"
read -ra codes <<< "$CURL_CODES"
i=$(( n <= ${#codes[@]} ? n - 1 : ${#codes[@]} - 1 ))
exit "${codes[$i]}"
"""

FAKE_PKILL = """#!/usr/bin/env bash
echo "pkill $*" >> "$CALLS"
"""


def watchdog(tmp_path: Path, codes: str) -> subprocess.CompletedProcess[str]:
    bin_dir = write_bin(tmp_path, curl=QUEUE_CURL, pkill=FAKE_PKILL)
    return subprocess.run(
        ["bash", str(SCRIPTS / "s3-watchdog.sh"), "9000"],
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
        env={
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "CALLS": str(tmp_path / "calls"),
            "COUNT": str(tmp_path / "count"),
            "CURL_CODES": codes,
            "S3_WATCHDOG_LIMIT": "0",
            "S3_WATCHDOG_INTERVAL": "0",
        },
    )


def test_watchdog_closes_the_tunnel_to_a_hung_storage(tmp_path: Path) -> None:
    result = watchdog(tmp_path, "0 28")

    assert result.returncode == 0
    assert calls(tmp_path) == [r"pkill -f ^ssh .* -L 9000:127\.0\.0\.1:9000 stand$"]
    assert "туннель закрыт" in result.stdout


def test_watchdog_leaves_a_refused_connection_to_tofu(tmp_path: Path) -> None:
    """Отказ в соединении — не зависание: OpenTofu падает на нём сам."""
    watchdog(tmp_path, "7 7 52 28")

    assert (tmp_path / "count").read_text().strip() == "4"
    assert len(calls(tmp_path)) == 1


def tunnel_command() -> str:
    """Команда туннеля из s3-tunnel.sh так, как её видит pkill -f."""
    script = (SCRIPTS / "s3-tunnel.sh").read_text()
    (line,) = re.findall(r"^ssh .* -L \"\$forward\" stand$", script, re.MULTILINE)
    return str(line).replace('"$forward"', "9000:127.0.0.1:9000")


def test_watchdog_and_reopening_find_the_tunnel_they_open() -> None:
    """Шаблоны pkill должны совпасть с туннелем: иначе повторное открытие упадёт на занятом порте."""
    watchdog_script = (SCRIPTS / "s3-watchdog.sh").read_text()
    assert 'pkill -f "^ssh .* -L ${forward} stand\\$"' in watchdog_script
    forward = "9000:127\\.0\\.0\\.1:9000"
    assert re.fullmatch(rf"^ssh .* -L {forward} stand$", tunnel_command())
    tunnel_script = (SCRIPTS / "s3-tunnel.sh").read_text()
    assert 'pkill -f "^ssh .* -L ${forward//./\\\\.} stand\\$"' in tunnel_script


def test_storage_tunnel_tolerates_a_longer_outage_than_the_master() -> None:
    assert "-o ServerAliveCountMax=12" in tunnel_command()


def test_storage_tunnel_does_not_hang_on_connect() -> None:
    """Туннель открывают как раз при проблемах со связью: без ConnectTimeout ssh ждёт системный TCP-таймаут."""
    assert "-o ConnectTimeout=15" in tunnel_command()


# Подложный curl туннеля: коды ответа по очереди из CODES, последний — дальше.
FAKE_PROBE = """#!/usr/bin/env bash
echo "curl $*" >> "$CALLS"
n=$(cat "$COUNT" 2>/dev/null || echo 0)
echo $((n + 1)) > "$COUNT"
read -ra codes <<< "$CODES"
i=$(( n < ${#codes[@]} ? n : ${#codes[@]} - 1 ))
printf '%s' "${codes[$i]}"
"""
RECORD = """#!/usr/bin/env bash
echo "$(basename "$0") $*" >> "$CALLS"
"""


def open_tunnel(tmp_path: Path, codes: str, wait: str = "30") -> subprocess.CompletedProcess[str]:
    bin_dir = write_bin(tmp_path, curl=FAKE_PROBE, ssh=RECORD, pkill=RECORD, nohup=RECORD, sleep=RECORD)
    return subprocess.run(
        # Порт, который на машине разработчика никто не слушает: проверка, что
        # прежний туннель закрылся, идёт по настоящему /dev/tcp.
        ["bash", str(SCRIPTS / "s3-tunnel.sh"), "59997"],
        capture_output=True,
        text=True,
        check=False,
        env={
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "CALLS": str(tmp_path / "calls"),
            "COUNT": str(tmp_path / "count"),
            "CODES": codes,
            "S3_TUNNEL_WAIT": wait,
            "REPORT_DIR": str(tmp_path / "report"),
        },
    )


def test_tunnel_waits_for_the_storage_to_answer(tmp_path: Path) -> None:
    """Порт на петле открыт сразу — его слушает ssh; готовность — первый ответ HTTP хранилища (#211)."""
    result = open_tunnel(tmp_path, "000 000 403")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "хранилище отвечает (HTTP 403)" in result.stdout
    assert (tmp_path / "count").read_text().strip() == "3"


def test_tunnel_does_not_take_a_starting_storage_for_ready(tmp_path: Path) -> None:
    """503 — хранилище ещё поднимается: создание бакета упало бы; ждём настоящего ответа."""
    result = open_tunnel(tmp_path, "503 502 200")

    assert result.returncode == 0, result.stdout + result.stderr
    assert (tmp_path / "count").read_text().strip() == "3"


def test_tunnel_probe_waits_as_long_as_the_watchdog() -> None:
    """Без --max-time зависшее хранилище повесит шаг до таймаута job'а; меньше, чем у сторожа, —
    медленное, но живое хранилище туннель счёл бы мёртвым, а восстановление сдалось бы."""
    tunnel = (SCRIPTS / "s3-tunnel.sh").read_text()
    watchdog = (SCRIPTS / "s3-watchdog.sh").read_text()
    assert "--max-time 10 " in tunnel and "--max-time 10 " in watchdog


def test_tunnel_gives_up_on_a_port_still_busy(tmp_path: Path) -> None:
    """Прежний ssh умирает не сразу: ждём порт до 15 с, а не дождались — внятная ошибка, а не «Address in use»."""
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 59997))
        busy.listen()
        result = open_tunnel(tmp_path, "200")

    assert result.returncode == 1
    assert "::error::порт 59997 занят и через 15 с после закрытия прежнего туннеля" in result.stdout
    assert calls(tmp_path).count("sleep 0.25") == 60
    assert not any(c.startswith("ssh ") for c in calls(tmp_path))


def test_tunnel_fails_when_the_storage_never_answers(tmp_path: Path) -> None:
    """ssh поднял проброс, а хранилище молчит: шаг падает здесь, а не потом на `tofu init`."""
    result = open_tunnel(tmp_path, "000", wait="0")

    assert result.returncode == 1
    assert "::error::туннель поднялся, но хранилище за ним не ответило за 0 с" in result.stdout
    assert not any(c.startswith("nohup ") for c in calls(tmp_path))


# --- сверка вершины -------------------------------------------------------------

FAKE_GH = """#!/usr/bin/env bash
echo "gh $*" >> "$CALLS"
[ -n "${GH_FAIL:-}" ] && { echo "HTTP 502" >&2; exit 1; }
echo "$TIP"
"""


def check_tip(tmp_path: Path, **env: str) -> tuple[subprocess.CompletedProcess[str], str, Path]:
    bin_dir = write_bin(tmp_path, gh=FAKE_GH)
    output = tmp_path / "output"
    output.touch()
    report = tmp_path / "report"
    result = subprocess.run(
        ["bash", str(SCRIPTS / "deploy" / "check-tip.sh")],
        capture_output=True,
        text=True,
        check=False,
        env={
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "CALLS": str(tmp_path / "calls"),
            "GITHUB_OUTPUT": str(output),
            "GITHUB_REPOSITORY": "o/r",
            "REPORT_DIR": str(report),
            "SHA": "a" * 40,
            **env,
        },
    )
    return result, output.read_text(), report


def test_tip_still_at_the_commit_deploys(tmp_path: Path) -> None:
    result, output, report = check_tip(tmp_path, TIP="a" * 40)

    assert result.returncode == 0, result.stderr
    assert output == "deploy=true\n"
    assert calls(tmp_path) == ["gh api repos/o/r/commits/develop --jq .sha"]
    assert not (report / "stale-tip").exists()


def test_stale_rerun_is_skipped_without_failing(tmp_path: Path) -> None:
    result, output, report = check_tip(tmp_path, TIP="b" * 40)

    assert result.returncode == 0, result.stderr
    assert output == "deploy=false\n"
    assert f"::notice::{'a' * 40} уже не вершина develop ({'b' * 40})" in result.stdout
    assert (report / "stale-tip").read_text().strip() == "b" * 40


@pytest.mark.parametrize("env", [{"GH_FAIL": "1", "TIP": ""}, {"TIP": ""}])
def test_unknown_tip_does_not_deploy(tmp_path: Path, env: dict[str, str]) -> None:
    result, output, _ = check_tip(tmp_path, **env)

    assert result.returncode != 0
    assert "deploy=" not in output


def deploy_steps() -> list[dict[str, object]]:
    workflow = yaml.safe_load(DEPLOY_WORKFLOW.read_text())
    return list(workflow["jobs"]["deploy"]["steps"])


FRESH = "steps.tip.outputs.deploy == 'true'"


def test_every_step_after_the_tip_check_waits_for_it() -> None:
    """Пропуск устаревшего коммита останавливает весь выкат, а не его часть."""
    steps = deploy_steps()
    ids = [str(s["id"]) for s in steps]
    after = steps[ids.index("tip") + 1:]
    unguarded = {str(s["id"]): s.get("if") for s in after if s.get("if") != FRESH}
    # Остальные идут только после шага, который сам ждёт сверки: без него их
    # условие ложно.
    assert set(unguarded) == {"recover", "state_artifact", "api_logs", "prune", "summary"}, unguarded
    assert unguarded["summary"] == "always()"
    for step_id in ("recover", "state_artifact", "api_logs", "prune"):
        assert re.search(r"steps\.(infra|plan|apply|recover)\.outcome == '(failure|success)'", str(unguarded[step_id]))


def test_tip_check_comes_before_anything_touches_the_stand() -> None:
    ids = [str(s["id"]) for s in deploy_steps()]
    assert ids[: ids.index("tip") + 1] == ["start", "checkout", "tip"]
    tip = deploy_steps()[2]
    assert tip["env"] == {"GH_TOKEN": "${{ github.token }}", "SHA": "${{ needs.gate.outputs.sha }}"}


def step(step_id: str) -> dict[str, object]:
    return next(s for s in deploy_steps() if s["id"] == step_id)


def test_recovery_runs_after_every_step_that_locks_the_state() -> None:
    """И после отмены или таймаута job'а: у оборванного шага исход `cancelled`, а не `failure`,
    и `failure()` тогда ложно — нужен `!success()`."""
    recover_step = step("recover")
    condition = str(recover_step["if"])
    assert condition.startswith("!success() && (")
    for step_id in ("infra", "plan", "apply"):
        assert f"steps.{step_id}.outcome == 'failure'" in condition
        assert f"steps.{step_id}.outcome == 'cancelled'" in condition
    interrupted = str(recover_step["env"]["INTERRUPTED"])  # type: ignore[index]
    for step_id in ("infra", "plan", "apply"):
        assert f"steps.{step_id}.outcome == 'cancelled'" in interrupted


def test_recovery_step_has_a_timeout() -> None:
    """Сумма ожиданий в recover-state.sh — 9,5 мин; без потолка шаг съел бы остаток job'а."""
    assert step("recover")["timeout-minutes"] == 12


def test_unsaved_state_leaves_the_runner_only_encrypted_and_briefly() -> None:
    artifact = step("state_artifact")
    assert str(artifact["uses"]).startswith("actions/upload-artifact@")
    params = artifact["with"]
    assert isinstance(params, dict)
    assert str(params["path"]).endswith("/deploy-report/errored.tfstate.enc")
    assert params["retention-days"] == 1
    assert params["if-no-files-found"] == "ignore"
    condition = str(artifact["if"])
    assert condition.startswith("!success() && (")
    for outcome in ("failure", "cancelled"):
        assert f"steps.recover.outcome == '{outcome}'" in condition


def test_deploys_queue_instead_of_cancelling_the_waiting_one() -> None:
    """При `queue: single` перезапуск старого прогона отменил бы ждущий прогон вершины."""
    concurrency = yaml.safe_load(DEPLOY_WORKFLOW.read_text())["concurrency"]
    assert concurrency == {"group": "deploy", "cancel-in-progress": False, "queue": "max"}


def test_scripts_called_from_the_workflow_are_executable() -> None:
    """deploy.yml зовёт скрипты по пути, без bash: без бита x шаг упадёт на Permission denied."""
    called = set(re.findall(r"\.github/scripts/[\w/.-]+\.sh", DEPLOY_WORKFLOW.read_text()))
    assert called
    for path in sorted(called):
        assert os.access(path, os.X_OK), path


def test_state_commands_wait_for_a_short_foreign_lock() -> None:
    """Каждый plan, apply и state mv деплоя ждёт чужую короткую блокировку, а не падает сразу.

    Шаг «Поднять базу и брокер» зовёт infra.sh (#220): его plan и apply
    сверяются так же, как у plan.sh и apply.sh, — все команды, с продолжениями
    строк, а не первая.
    """
    infra = next(s for s in deploy_steps() if s["id"] == "infra")
    assert str(infra["run"]).strip().splitlines()[-1] == ".github/scripts/deploy/infra.sh"
    expected = {"infra.sh": {"plan", "apply", "state mv"}, "plan.sh": {"plan"}, "apply.sh": {"apply"}}
    for script, verbs in expected.items():
        text = (SCRIPTS / "deploy" / script).read_text()
        commands = re.findall(
            r"^\s*tofu -chdir=infra (plan|apply|state mv)\b((?:[^\n]*\\\n)*[^\n]*)$", text, re.MULTILINE
        )
        assert {verb for verb, _ in commands} == verbs, (script, commands)
        for verb, rest in commands:
            assert "-lock-timeout=2m" in rest, (script, verb)
