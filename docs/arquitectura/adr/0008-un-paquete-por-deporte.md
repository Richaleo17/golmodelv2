# ADR 0008 · Un paquete aislado por deporte, con contrato de cuatro funciones

- **Estado:** aceptado (aprobado por el dueño del repositorio, Richaleo17, el 2026-12-22).
  Describe algo que el código ya cumple; el punto 5 es objetivo.
- **Fecha:** 2026-12-11
- **Reglas que toca:** R13

## Contexto
- NFL, NBA y tenis se agregaron como paquetes paralelos (`motor_nfl/`, `motor_nba/`, `motor_tenis/`) con tablas propias
  y sin tocar `partidos`, `predicciones`, `cuotas` ni `picks`.
- Los tres `servicio.py` exponen las mismas cuatro funciones (`actualizar`, `semana`, `dashboard`, `piernas_parlay`),
  pero sin interfaz escrita.
- Sus modelos se parecen poco entre sí: no hay un «modelo común» que extraer.
- Lo que sí está copiado es el pegamento: los bloques de rutas por deporte en `api/main.py` y algunas funciones.

## Decisión
1. Cada deporte es un paquete `motor_<x>/` aislado: no importa a otro deporte, y del núcleo solo lo que es común a todos:
   `ingesta.proveedores.http`, `modelos.devig`, `modelos.lineas`, `motor.valor`, `motor.bankroll`, `momios`, `config` y
   `casas`. El fútbol solo lo conoce en las entradas y en `servicios/parlays_usuario.py`.
2. El contrato son las cuatro funciones de `servicio.py` y la clase `Fuente<X>` de `datos.py` (firmas en
   `06_deportes.md`).
3. Cada deporte escribe solo tablas con su prefijo.
4. El fútbol **no** se reescribe para cumplir este contrato: es el núcleo y usa el pipeline.
5. Lo que es igual para todos (momios, EV y dinero, líneas alternativas, registro de corridas) se comparte desde el
   núcleo; no se copia por deporte **(objetivo)**. Lo que tiene costo o cupo sigue R17. El quitado de margen no se unifica
   con este ADR.

## Alternativas consideradas
| Alternativa | Por qué no |
|---|---|
| Un marco común con clase base para todos los deportes, fútbol incluido | Los modelos y las fuentes no se parecen; obligaría a reescribir el fútbol |
| Meter los deportes en las tablas del fútbol (`partidos`, `cuotas`) | Mezclaría reglas de inmutabilidad y de liquidación que no aplican igual |
| Un repositorio por deporte | Comparten pantalla, parlays, usuarios y despliegue |

## Consecuencias
- Un deporte se puede apagar (`<x>.activo`) o quitar sin tocar el fútbol.
- Agregar un deporte toca unos 10 archivos. Sus rutas ya salen de un registro (`api/rutas/deportes.py`); su paso del job y
  su entrada en parlays, todavía no.

## Cómo se comprueba
La prueba del contrato de deporte (R13) y `tests/test_deportes_contrato.py`.
