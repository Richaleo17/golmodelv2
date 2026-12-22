"""El check obligatorio: verde solo si corrieron y pasaron todas las partes de la suite, y entre todas suman el conjunto completo.

Recibe en NEEDS el `toJSON(needs)` del flujo: el resultado de los jobs `partes` y el acta que dejó cada uno
(tests/partes.py). Lo que falte o no se entienda cuenta como falla. Solo usa la biblioteca estándar.
"""
import json
import os
import sys


def problemas(partes: dict) -> list[str]:
    if partes["result"] != "success":
        return [f"no todas las partes pasaron (resultado: {partes['result'] or 'ninguno'})"]
    actas = [json.loads(a) for a in partes["outputs"].values() if a]
    if not actas:
        return ["ninguna parte dejó su acta"]
    de, total, huella_total = actas[0]["de"], actas[0]["total"], actas[0]["huella_total"]
    if any((a["de"], a["total"], a["huella_total"]) != (de, total, huella_total) for a in actas):
        return ["las partes no partieron del mismo conjunto de pruebas"]
    if sorted(a["parte"] for a in actas) != list(range(1, de + 1)):
        return [f"se esperaban las partes 1 a {de} y llegaron {sorted(a['parte'] for a in actas)}"]
    corridas = sum(a["corridas"] for a in actas)
    if not total or corridas != total or sum(int(a["huella"], 16) for a in actas) % 2**256 != int(huella_total, 16):
        return [f"las partes no suman el conjunto completo: corrieron {corridas} de {total}"]
    print(f"{total} pruebas en {de} partes, {sum(a['saltadas'] for a in actas)} saltadas (el motivo está en su parte)")
    return []


if __name__ == "__main__":
    try:
        lista = problemas(json.loads(os.environ["NEEDS"])["partes"])
    except (KeyError, TypeError, ValueError, AttributeError) as e:
        lista = [f"no se entienden los resultados de las partes ({type(e).__name__})"]
    for p in lista:
        print(f"::error title=pruebas::{p}")
    sys.exit(bool(lista))
