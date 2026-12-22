## Qué cambia y por qué


## Cómo se probó
<!-- Comando y resultado: cuántas pasan, fallan y se saltan. -->


## Cómo se revierte
<!-- Normalmente `git revert`. Di qué pasa con los datos ya guardados. -->


## Revisión a mano
Lo que las pruebas no ven. Marca lo que cumple y escribe «no aplica» en lo demás.

- [ ] Las rutas nuevas solo validan, llaman a un servicio y responden.
- [ ] Las pantallas muestran números calculados por la API; no calculan.
- [ ] Toda llamada a un proveedor con costo pasa por `Presupuesto`.
- [ ] Un trabajo de fondo nuevo deja su fila en `ejecuciones` y toma un candado de la base.
- [ ] Funciona con una sola instancia y no empeora el caso de dos.
- [ ] Cada clave de configuración nueva existe en el YAML y alguien la lee; si hay valor por defecto, es el del YAML.
- [ ] Lo que se muestra o decide queda guardado con lo necesario para reconstruirlo.
- [ ] Ningún cálculo usa datos posteriores al momento de la decisión; `ahora` entra como parámetro.
- [ ] Las migraciones solo agregan, y las tablas inmutables no reciben `UPDATE` ni `DELETE`.
- [ ] La documentación que toca cambia en este mismo pull request.
- [ ] Ninguna prueba se borró, se saltó ni se ablandó, y `tests/exclusiones_ci.txt` no creció.
