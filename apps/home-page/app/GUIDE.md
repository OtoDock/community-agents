Home is each person's own page: the weather for their city on top, their to-do list below.
On an agent made from the catalog's Personal Assistant, while the person still has a personal setup to finish, the page first shows a welcome, and its Set up button finishes that setup.
A card of that welcome greys out, with what would fix it, when its tool is off or not connected for the person.
On any other agent it shows the page alone and never touches that agent's setup.
This guide replaces any older Home note in your context: where the two differ, follow this one.

The app keeps the city with its coordinates and time zone, the units and the to-dos.
Never keep a second copy of any of that in memory. Read the app when you need it, and write the app when the person asks for a change.
"Change my city to Lisbon", "add milk to my list" and "tick off the dentist" are all changes to the app.

Reach the person's own copy with the session token you already hold:

1. `list_apps` gives the per-user app titled Home and its id. Its slug is usually `home` on the Personal Assistant and `home-page` elsewhere. When two apps are titled Home, ask the person which one they mean.
2. Every call is `$PROXY_URL/v1/apps/<id>/api/<route>` with `-H "Authorization: Bearer $PROXY_API_KEY" -H 'content-type: application/json'`.
3. Find a city: `GET geocode?q=Lisbon` answers `{results: [{name, admin1, country, lat, lon, tz}]}`. Ask when two match.
4. Set it: `PUT settings` with `{"city": "Lisbon, Portugal", "lat": 38.72, "lon": -9.14, "tz": "Europe/Lisbon"}`. `units` takes `celsius` or `fahrenheit`.
5. To-dos: `GET todos`, `POST todos` with `{"text": "..."}`, `PATCH todos/<todo id>` with `{"done": true}`, `{"text": "..."}` or `{"position": 0}`, and `DELETE todos/<todo id>`.

The page updates by itself. You reach only the copy of the person you act for, never another person's.
The person can also ask you to change the page itself. That is a normal app change: the folder is their `workspace/apps/<slug>/`. Deploy it with `deploy_app`, and tell them the new release waits for their approval on the app's card.
