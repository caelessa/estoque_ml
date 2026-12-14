"""Utilitário local. Não carrega a aplicação nem abre conexão com o banco."""
import sys
from getpass import getpass

from werkzeug.security import generate_password_hash


def main():
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise SystemExit("Use um terminal privado, sem redirecionamento.")
    password = getpass("Senha administrativa (mínimo 16 caracteres): ")
    if len(password.strip()) < 16 or len(password) > 1024:
        raise SystemExit("Escolha uma senha de 16 a 1024 caracteres.")
    if password != getpass("Confirme a senha: "):
        raise SystemExit("As senhas não coincidem.")
    print(generate_password_hash(password, method="scrypt:32768:8:1", salt_length=16))


if __name__ == "__main__":
    main()
