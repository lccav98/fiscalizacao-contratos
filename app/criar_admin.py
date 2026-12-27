"""Primeiro acesso em instalação real: `python -m app.criar_admin "Nome" email`."""
import getpass
import sys

from .db import auditar, preparar, transacao
from .seguranca import hash_senha

if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit('Uso: python -m app.criar_admin "Nome" email')
    preparar()
    with transacao() as con:
        if con.execute("select 1 from usuarios where perfil='admin' and ativo").fetchone():
            sys.exit("Já existe administrador. Crie os demais usuários pela tela Administração.")
        senha = getpass.getpass("Senha (mínimo de 10 caracteres): ")
        if len(senha) < 10:
            sys.exit("Senha curta demais.")
        i = con.execute("insert into usuarios (nome,email,perfil,senha_hash) values (%s,%s,'admin',%s) returning id",
                        (sys.argv[1], sys.argv[2].strip().lower(), hash_senha(senha))).fetchone()["id"]
        auditar(con, i, "usuario_salvo", "usuario", i, depois={"perfil": "admin", "origem": "criar_admin"})
    print("Administrador criado.")
