%%%-------------------------------------------------------------------
%%% @doc charging_security_tests
%%% Network-exposure and cross-site request tests for the charging API.
%%%
%%% Requests are sent over a raw TCP socket so that the Host, Origin,
%%% Sec-Fetch-Site and Content-Type headers are exactly what a browser (or an
%%% attacker page in one) would send. Nothing leaves the loopback interface.
%%% @end
%%%-------------------------------------------------------------------
-module(charging_security_tests).
-include_lib("eunit/include/eunit.hrl").

-define(PORT, 8085).
-define(HOST, "127.0.0.1:8085").

security_test_() ->
    {setup,
     fun() ->
         application:ensure_all_started(inets),
         {ok, _} = application:ensure_all_started(charging_service),
         charging_server:reset_state(),
         ok
     end,
     fun(_) ->
         os:unsetenv("CHARGING_HOST"),
         os:unsetenv("CHARGING_ALLOW_REMOTE"),
         os:unsetenv("CHARGING_ALLOWED_HOSTS"),
         charging_server:reset_state(),
         ok
     end,
     [
      {"[SEC-01] listener is bound to the loopback address", fun listener_is_loopback/0},
      {"[SEC-02] non-loopback bind needs CHARGING_ALLOW_REMOTE=1", fun bind_rules/0},
      {"[SEC-03] CHARGING_HOST=0.0.0.0 alone is refused", fun env_bind_refused/0},
      {"[SEC-04] local JSON clients are still served", fun local_clients_served/0},
      {"[SEC-05] cross-origin top-up is rejected and not applied", fun cross_origin_topup_rejected/0},
      {"[SEC-06] simple form POSTs (text/plain, urlencoded) are rejected", fun simple_form_posts_rejected/0},
      {"[SEC-07] Sec-Fetch-Site cross-site is rejected", fun fetch_site_rejected/0},
      {"[SEC-08] DNS-rebinding Host header is rejected", fun rebinding_host_rejected/0},
      {"[SEC-09] body-less cross-site fault injection cannot reset the ledger", fun fault_simulate_csrf_rejected/0},
      {"[SEC-10] CHARGING_ALLOWED_HOSTS adds served host names", fun allowed_hosts_env/0},
      {"[SEC-11] no CORS headers are sent", fun no_cors_headers/0}
     ]}.

%%--------------------------------------------------------------------
%% Tests
%%--------------------------------------------------------------------

listener_is_loopback() ->
    ?assertEqual({{127, 0, 0, 1}, ?PORT}, ranch:get_addr(charging_http_listener)).

bind_rules() ->
    ?assertEqual({ok, {127, 0, 0, 1}}, charging_http:bind_ip("127.0.0.1", false)),
    ?assertEqual({ok, {127, 0, 0, 1}}, charging_http:bind_ip("localhost", false)),
    ?assertEqual({ok, {0, 0, 0, 0, 0, 0, 0, 1}}, charging_http:bind_ip("::1", false)),
    ?assertMatch({error, {remote_bind_not_allowed, _}}, charging_http:bind_ip("0.0.0.0", false)),
    ?assertMatch({error, {remote_bind_not_allowed, _}}, charging_http:bind_ip("::", false)),
    ?assertMatch({error, {remote_bind_not_allowed, _}}, charging_http:bind_ip("192.168.1.20", false)),
    ?assertMatch({error, {invalid_bind_address, _}}, charging_http:bind_ip("not an address", false)),
    ?assertEqual({ok, {0, 0, 0, 0}}, charging_http:bind_ip("0.0.0.0", true)).

env_bind_refused() ->
    ?assertEqual({ok, {127, 0, 0, 1}}, charging_http:listen_ip()),
    os:putenv("CHARGING_HOST", "0.0.0.0"),
    try
        ?assertMatch({error, {remote_bind_not_allowed, _}}, charging_http:listen_ip()),
        os:putenv("CHARGING_ALLOW_REMOTE", "1"),
        ?assertEqual({ok, {0, 0, 0, 0}}, charging_http:listen_ip())
    after
        os:unsetenv("CHARGING_HOST"),
        os:unsetenv("CHARGING_ALLOW_REMOTE")
    end.

local_clients_served() ->
    {200, _, _} = raw("GET", "/health", [{"Host", ?HOST}], ""),
    {200, _, _} = raw("GET", "/health", [{"Host", "localhost:8085"}, {"Sec-Fetch-Site", "none"}], ""),
    Quote = <<"{\"account_id\": \"acc-ue1\", \"destination\": \"domestic\", \"duration\": 10}">>,
    {200, _, _} = raw("POST", "/v1/rating/quote", [{"Host", ?HOST}, {"Content-Type", "application/json"}], Quote),
    {200, _, _} = raw("POST", "/v1/rating/quote",
                      [{"Host", ?HOST}, {"Content-Type", "application/json; charset=utf-8"}], Quote).

cross_origin_topup_rejected() ->
    Before = balance("acc-ue1"),
    Body = <<"{\"amount\": 50}">>,
    {403, _, Resp} = raw("POST", "/v1/accounts/acc-ue1/topup",
                         [{"Host", ?HOST}, {"Origin", "http://evil.example"},
                          {"Content-Type", "application/json"}], Body),
    ?assertNotEqual(nomatch, binary:match(Resp, <<"Cross-origin">>)),
    {403, _, _} = raw("POST", "/v1/accounts/acc-ue1/topup",
                      [{"Host", ?HOST}, {"Origin", "null"}, {"Content-Type", "application/json"}], Body),
    ?assertEqual(Before, balance("acc-ue1")).

simple_form_posts_rejected() ->
    Before = balance("acc-ue2"),
    Json = <<"{\"amount\": 50}">>,
    %% A browser that omits Origin: the JSON body arrives as text/plain.
    {415, _, _} = raw("POST", "/v1/accounts/acc-ue2/topup",
                      [{"Host", ?HOST}, {"Content-Type", "text/plain"}], Json),
    %% A classic HTML form post from another site.
    {403, _, _} = raw("POST", "/v1/accounts/acc-ue2/topup",
                      [{"Host", ?HOST}, {"Origin", "http://evil.example"},
                       {"Content-Type", "application/x-www-form-urlencoded"}], <<"amount=50">>),
    {415, _, _} = raw("POST", "/v1/accounts/acc-ue2/topup", [{"Host", ?HOST}], Json),
    ?assertEqual(Before, balance("acc-ue2")).

fetch_site_rejected() ->
    Before = balance("acc-ue3"),
    Body = <<"{\"amount\": 50}">>,
    lists:foreach(fun(Site) ->
        {403, _, _} = raw("POST", "/v1/accounts/acc-ue3/topup",
                          [{"Host", ?HOST}, {"Sec-Fetch-Site", Site},
                           {"Content-Type", "application/json"}], Body)
    end, ["cross-site", "same-site"]),
    {403, _, _} = raw("GET", "/v1/accounts", [{"Host", ?HOST}, {"Sec-Fetch-Site", "cross-site"}], ""),
    ?assertEqual(Before, balance("acc-ue3")).

rebinding_host_rejected() ->
    Before = balance("acc-ue1"),
    {403, _, Resp} = raw("GET", "/v1/accounts", [{"Host", "evil.example:8085"}], ""),
    ?assertEqual(nomatch, binary:match(Resp, <<"acc-ue1">>)),
    {403, _, _} = raw("POST", "/v1/accounts/acc-ue1/topup",
                      [{"Host", "evil.example:8085"}, {"Content-Type", "application/json"}],
                      <<"{\"amount\": 50}">>),
    %% No Host at all: Cowboy itself rejects the HTTP/1.1 request (400).
    {NoHostCode, _, _} = raw("GET", "/v1/accounts", [], ""),
    ?assert(lists:member(NoHostCode, [400, 403])),
    ?assertEqual(Before, balance("acc-ue1")).

fault_simulate_csrf_rejected() ->
    Pid = whereis(charging_server),
    ?assert(is_pid(Pid)),
    {403, _, _} = raw("POST", "/v1/fault/simulate",
                      [{"Host", ?HOST}, {"Origin", "http://evil.example"}, {"Content-Type", "text/plain"}], ""),
    {403, _, _} = raw("POST", "/v1/fault/simulate", [{"Host", ?HOST}, {"Sec-Fetch-Site", "cross-site"}], ""),
    timer:sleep(200),
    ?assertEqual(Pid, whereis(charging_server)).

allowed_hosts_env() ->
    {403, _, _} = raw("GET", "/health", [{"Host", "charging.lab:8085"}], ""),
    os:putenv("CHARGING_ALLOWED_HOSTS", "charging.lab, 10.0.0.5:8085"),
    try
        {200, _, _} = raw("GET", "/health", [{"Host", "charging.lab:8085"}], ""),
        {200, _, _} = raw("GET", "/health", [{"Host", "10.0.0.5:8085"}], ""),
        {403, _, _} = raw("GET", "/health", [{"Host", "10.0.0.6:8085"}], "")
    after
        os:unsetenv("CHARGING_ALLOWED_HOSTS")
    end.

no_cors_headers() ->
    lists:foreach(fun({Method, Path, Extra}) ->
        {_, Headers, _} = raw(Method, Path, [{"Host", ?HOST} | Extra], ""),
        ?assertEqual(nomatch, binary:match(Headers, <<"access-control-">>))
    end, [{"GET", "/health", []}, {"GET", "/v1/accounts", []},
          {"OPTIONS", "/v1/accounts/acc-ue1/topup",
           [{"Access-Control-Request-Method", "POST"}, {"Origin", "http://evil.example"}]}]).

%%--------------------------------------------------------------------
%% Helpers
%%--------------------------------------------------------------------

balance(Account) ->
    {200, _, Body} = raw("GET", "/v1/accounts/" ++ Account ++ "/balance", [{"Host", ?HOST}], ""),
    maps:get(<<"balance_available">>, jsx:decode(Body, [return_maps])).

%% raw(Method, Path, Headers, Body) -> {StatusCode, LowercasedHeaderBlock, Body}
raw(Method, Path, Headers, Body) ->
    {ok, Sock} = gen_tcp:connect({127, 0, 0, 1}, ?PORT, [binary, {active, false}, {packet, raw}], 5000),
    HeaderLines = [[Name, ": ", Value, "\r\n"] || {Name, Value} <- Headers],
    Request = [Method, " ", Path, " HTTP/1.1\r\n", HeaderLines,
               "Content-Length: ", integer_to_list(iolist_size(Body)), "\r\n",
               "Connection: close\r\n\r\n", Body],
    ok = gen_tcp:send(Sock, Request),
    Response = recv_all(Sock, <<>>),
    gen_tcp:close(Sock),
    [StatusLine, Rest] = binary:split(Response, <<"\r\n">>),
    [_Version, Code | _] = binary:split(StatusLine, <<" ">>, [global]),
    [HeaderBlock, RespBody] = binary:split(Rest, <<"\r\n\r\n">>),
    {binary_to_integer(Code), string:lowercase(HeaderBlock), RespBody}.

recv_all(Sock, Acc) ->
    case gen_tcp:recv(Sock, 0, 5000) of
        {ok, Data} -> recv_all(Sock, <<Acc/binary, Data/binary>>);
        {error, closed} -> Acc
    end.
