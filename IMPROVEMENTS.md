# Improvements / ideas pendientes

Cosas que quiero hacer, en ningun orden particular. Algunas son faciles, otras las dejo para cuando tenga mas tiempo.

---

## Backend

- **`/api/ask` no streaming** — ahora mismo esta ahi pero basicamente es redundante con el streaming. Plantearse si eliminarlo o dejarlo como "modo compatibilidad".

- **Autenticacion basica** — si alguien lo despliega en un servidor publico, ahora mismo no hay nada que proteja la API. Un token en header o incluso HTTP Basic ya seria algo.

- **Persistir conexiones externas** — las conexiones PostgreSQL/MySQL se pierden al reiniciar el backend. Guardarlas en conversations.db o en un fichero aparte para que sobrevivan reinicios.

- **Varias consultas por pregunta** — ahora se ejecuta una sola consulta de lectura por respuesta. Estaria bien poder ejecutar varias, validando cada una por separado, y mostrar todos los resultados.

---

## Frontend

- **Zoom/fullscreen en charts** — a veces quiero ver el grafico mas grande sin exportarlo. Un modal fullscreen con el chart redimensionado seria util.

- **Atajos de teclado** — `Ctrl+Enter` para enviar la pregunta ya funciona, pero me gustaria `Ctrl+K` para nueva conversacion, `Ctrl+/` para abrir el schema explorer. Pequeno detalle pero lo uso mucho.

- **Editar pregunta** — una vez enviada no hay forma de editar y reenviar. Tener un boton de editar en el mensaje de usuario ahorraria tiempo.

- **Resaltar SQL diferente por intento** — cuando hay retries, el SQL final es distinto al del primer intento. Estaria bien mostrarlo de alguna forma (badge "corregido" o algo).

---

## UX / diseno

- **Onboarding mas corto** — el wizard esta bien. Probar con un "quick start" de un solo paso y dejarlo todo por defecto (Ollama en local si esta disponible, sino pedir la key de OpenAI).

- **Mobile** — no esta roto pero tampoco esta pensado para movil. El layout sidebar+chat colapsa mal en pantallas pequenas.

- **Historial de conversaciones buscable** — si tienes 30+ conversaciones, encontrar una es incomodo. Un input de busqueda encima de la lista del sidebar.

---

## Ideas mas grandes (para cuando haya tiempo)

- **Multiples datasources activos** — ahora solo hay uno activo a la vez. Podria ser interesante hacer JOINs entre un CSV subido y la DB por defecto.

- **Compartir conversacion** — exportar como link o como HTML renderizado para compartir con alguien sin que tenga que montar la app.

- **Plugin VSCode** — basicamente el mismo frontend pero dentro del IDE. Para devs que quieren hacer queries sobre sus bases de desarrollo sin salir del editor.

- **Memoria a largo plazo** — ahora el contexto son las ultimas 6 preguntas de la conversacion. Algo tipo "recuerda que en esta DB los usuarios inactivos tienen status=0" que persista entre conversaciones.

---

## Hecho

- Cache de sugerencias
- Limite de filas configurable
- CI GitHub Actions
- Tests con Vitest
- Paginacion en la tabla
- Ordenar columnas en tabla
- Limpiar componentes deprecated
- Mensajes de error mas claros (errores del proveedor LLM; faltan los de SQL)
