# Backend FINAL — login + Backbone (sem ADMIN_TOKEN)

Login com as mesmas rotas do APK + Backbone de torneio com as mesmas rotas do APK.
**Sem ADMIN_TOKEN:** painel e criação/edição de torneio liberados (nenhum token exigido).

## Login (mesmas rotas do APK)
`POST /api/v1/ping | userLogin | userLoginExternal | userConnect | refreshAccessToken | userGet | userChangeNick | userReport`
`GET /oauth2/auth` (Porter/Scopely PKCE) · Bearer `Authorization: Bearer <accessToken>`

## Backbone torneio (mesmas rotas do APK)
`POST /api/v2/tournamentGetList | tournamentGetData | tournamentPartyCreateInvite`
`POST /api/v1/tournamentGetScores | tournamentGetMatches | tournamentGetMatchesByIds | tournamentMatchGetGameSessions | tournamentSignup | tournamentProcessInvite | tournamentPartyAcceptInvite | tournamentPartyCreateCode | tournamentPartyJoinByCode | tournamentPartyRemoveUser`
`POST /api/v1/gameSessionCreate | gameSessionSetResult`

## Painel (sem token)
`GET /painel/` → publicar/atualizar o Torneio Clássico na Backbone com todos os 36 mapas,
região Photon disponível, URL pública da imagem, quantidade de gemas no prêmio do 1º lugar
e data/hora de início. Por padrão, começa imediatamente na região SA; ao escolher um horário futuro,
fica agendado e passa a Running na primeira consulta após o horário. O jogo mostra torneios apenas
para jogadores da região escolhida. O prêmio é metadado entregue ao jogo; o backend ainda não credita
gemas automaticamente.
API: `GET/POST /admin/api/tournaments`, `POST /admin/api/tournaments/<id>/status`,
`DELETE /admin/api/tournaments/<id>`, `GET /admin/api/stats`, `GET /admin/api/maps`,
`GET /admin/api/regions` (liberadas).

## Rodar
```bash
pip install -r requirements.txt
PORT=8000 python3 app.py
# jogo:   base -> http://<host>:8000
# painel: http://<host>:8000/painel/
```
AUTH_SECRET continua valendo só para assinar os access tokens do login (troque em produção).

## Teste realizado (sem nenhum ADMIN_TOKEN)
Login → cria clássico (201, sem header admin) → lista admin 200 → jogo GetList/GetData
(36 mapas) → signup/scores/party/refresh 200 → painel 200.
