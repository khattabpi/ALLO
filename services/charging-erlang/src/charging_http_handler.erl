%%%-------------------------------------------------------------------
%%% @doc charging_http_handler
%%% Cowboy HTTP request handler for the Telecom Charging REST API.
%%% Handles routing, JSON decoding/encoding via jsx, and status codes.
%%% @end
%%%-------------------------------------------------------------------
-module(charging_http_handler).
-behaviour(cowboy_handler).

-export([init/2]).

init(Req0, State) ->
    Method = cowboy_req:method(Req0),
    Path = cowboy_req:path(Req0),
    Req = case request_rejection(Method, Req0) of
        ok -> handle_request(Method, Path, Req0);
        {reject, Status, Message} -> reply_error(Status, Message, Req0)
    end,
    {ok, Req, State}.

%%--------------------------------------------------------------------
%% Request origin guard
%%--------------------------------------------------------------------
%% Legitimate clients (the Control Center backend and the call / verify scripts)
%% are not browsers: they send no Origin or Sec-Fetch-Site header and use a
%% loopback Host. Refusing browser cross-site signals blocks CSRF, including
%% body-less and text/plain form POSTs such as POST /v1/fault/simulate, and the
%% Host allow-list blocks DNS rebinding. No CORS headers are ever sent.
request_rejection(Method, Req) ->
    Host = lower(cowboy_req:header(<<"host">>, Req, <<>>)),
    {_LocalIp, LocalPort} = cowboy_req:sock(Req),
    Origin = cowboy_req:header(<<"origin">>, Req),
    FetchSite = lower(cowboy_req:header(<<"sec-fetch-site">>, Req, <<>>)),
    OwnOrigins = [<<"http://", Host/binary>>, <<"https://", Host/binary>>],
    Checks = [
        {not lists:member(Host, allowed_hosts(LocalPort)), 403,
         <<"Host '", Host/binary, "' is not served here; add it to CHARGING_ALLOWED_HOSTS if clients use that name">>},
        {Origin =/= undefined andalso not lists:member(lower(Origin), OwnOrigins), 403,
         <<"Cross-origin browser requests are not accepted by the charging API">>},
        {FetchSite =/= <<>> andalso not lists:member(FetchSite, [<<"same-origin">>, <<"none">>]), 403,
         <<"Cross-site browser requests are not accepted by the charging API">>},
        {Method =:= <<"POST">> andalso cowboy_req:has_body(Req) andalso not is_json_body(Req), 415,
         <<"Request bodies must be sent as application/json">>}
    ],
    case [{Status, Message} || {true, Status, Message} <- Checks] of
        [] -> ok;
        [{Status, Message} | _] -> {reject, Status, Message}
    end.

allowed_hosts(Port) ->
    P = integer_to_binary(Port),
    Bind = case os:getenv("CHARGING_HOST") of
        H when H =:= false; H =:= ""; H =:= "0.0.0.0"; H =:= "::" -> [];
        H -> [host_entry(H, P)]
    end,
    Extra = case os:getenv("CHARGING_ALLOWED_HOSTS") of
        false -> [];
        List -> [host_entry(Item, P) || Item <- string:split(List, ",", all), string:trim(Item) =/= ""]
    end,
    [<<"127.0.0.1:", P/binary>>, <<"localhost:", P/binary>>, <<"[::1]:", P/binary>>] ++ Bind ++ Extra.

%% Normalise "name", "name:port", "[v6]", "[v6]:port" or a bare IPv6 address.
host_entry(Value, P) ->
    V = lower(unicode:characters_to_binary(string:trim(Value))),
    Colons = length(binary:matches(V, <<":">>)),
    case {V, binary:match(V, <<"]:">>)} of
        {<<"[", _/binary>>, nomatch} -> <<V/binary, ":", P/binary>>;
        {<<"[", _/binary>>, _} -> V;
        _ when Colons =:= 1 -> V;
        _ when Colons =:= 0 -> <<V/binary, ":", P/binary>>;
        _ -> <<"[", V/binary, "]:", P/binary>>
    end.

is_json_body(Req) ->
    try cowboy_req:parse_header(<<"content-type">>, Req) of
        {<<"application">>, <<"json">>, _Params} -> true;
        _ -> false
    catch
        _:_ -> false
    end.

lower(Bin) when is_binary(Bin) -> string:lowercase(Bin).

%%--------------------------------------------------------------------
%% GET /health
%%--------------------------------------------------------------------
handle_request(<<"GET">>, <<"/health">>, Req) ->
    OtpRelease = list_to_binary(erlang:system_info(otp_release)),
    Payload = #{
        <<"status">> => <<"UP">>,
        <<"service">> => <<"charging-erlang">>,
        <<"version">> => <<"1.0.0">>,
        <<"otp_release">> => OtpRelease,
        <<"timestamp">> => current_iso8601()
    },
    reply_json(200, Payload, Req);

%%--------------------------------------------------------------------
%% GET /metrics
%%--------------------------------------------------------------------
handle_request(<<"GET">>, <<"/metrics">>, Req) ->
    {ok, Metrics} = charging_server:get_metrics(),
    reply_json(200, Metrics, Req);

%%--------------------------------------------------------------------
%% GET /v1/reconciliation
%%--------------------------------------------------------------------
handle_request(<<"GET">>, <<"/v1/reconciliation">>, Req) ->
    {ok, Report} = charging_server:reconcile(),
    StatusCode = case maps:get(<<"status">>, Report) of
        <<"PASS">> -> 200;
        _ -> 500
    end,
    reply_json(StatusCode, Report, Req);

%%--------------------------------------------------------------------
%% GET /v1/accounts
%%--------------------------------------------------------------------
handle_request(<<"GET">>, <<"/v1/accounts">>, Req) ->
    {ok, Accounts} = charging_server:get_all_accounts(),
    reply_json(200, #{<<"accounts">> => Accounts, <<"count">> => length(Accounts)}, Req);

%%--------------------------------------------------------------------
%% GET /v1/tariffs
%%--------------------------------------------------------------------
handle_request(<<"GET">>, <<"/v1/tariffs">>, Req) ->
    {ok, Tariffs} = charging_server:get_all_tariffs(),
    reply_json(200, #{<<"tariffs">> => Tariffs, <<"count">> => length(Tariffs)}, Req);

%%--------------------------------------------------------------------
%% GET /v1/accounts/:account_id/balance
%%--------------------------------------------------------------------
handle_request(<<"GET">>, <<"/v1/accounts/", Rest/binary>>, Req) ->
    case binary:split(Rest, <<"/">>, [global]) of
        [AccountId, <<"balance">>] ->
            case charging_server:get_balance(AccountId) of
                {ok, Account} ->
                    reply_json(200, Account, Req);
                {error, account_not_found} ->
                    reply_error(404, <<"Account not found">>, Req);
                {error, Reason} ->
                    reply_error(500, Reason, Req)
            end;
        [AccountId, <<"transactions">>] ->
            case charging_server:get_transactions(AccountId) of
                {ok, Txs} ->
                    reply_json(200, #{<<"account_id">> => AccountId, <<"transactions">> => Txs, <<"count">> => length(Txs)}, Req);
                {error, account_not_found} ->
                    reply_error(404, <<"Account not found">>, Req);
                {error, Reason} ->
                    reply_error(500, Reason, Req)
            end;
        _ ->
            reply_error(404, <<"Endpoint not found">>, Req)
    end;

%%--------------------------------------------------------------------
%% POST /v1/rating/quote
%%--------------------------------------------------------------------
handle_request(<<"POST">>, <<"/v1/rating/quote">>, Req0) ->
    with_json_body(Req0, fun(Body, Req) ->
        AccountId   = field([<<"account_id">>], Body, undefined),
        Destination = field([<<"destination">>], Body, <<"domestic">>),
        ServiceType = field([<<"service_type">>], Body, <<"voice">>),
        DNN         = field([<<"dnn">>], Body, <<"any">>),
        Duration    = field([<<"duration">>, <<"units">>], Body, 0.0),

        case AccountId =/= undefined of
            false ->
                reply_error(400, <<"Missing required field: account_id">>, Req);
            true ->
                case charging_server:quote_rate(AccountId, Destination, ServiceType, DNN, Duration) of
                    {ok, Quote} ->
                        reply_json(200, Quote, Req);
                    {error, account_not_found} ->
                        reply_error(404, <<"Account not found">>, Req);
                    {error, Reason} ->
                        reply_error(error_status(Reason), iolist_to_binary(io_lib:format("Rating failed: ~p", [Reason])), Req)
                end
        end
    end);

%%--------------------------------------------------------------------
%% POST /v1/charging/reserve
%%--------------------------------------------------------------------
handle_request(<<"POST">>, <<"/v1/charging/reserve">>, Req0) ->
    with_json_body(Req0, fun(Body, Req) ->
        AccountId   = field([<<"account_id">>], Body, undefined),
        SessionId   = field([<<"session_id">>], Body, undefined),
        ServiceType = field([<<"service_type">>], Body, <<"voice">>),
        EstAmount   = field([<<"estimated_amount">>, <<"amount">>], Body, undefined),

        case {AccountId, SessionId, EstAmount} of
            {undefined, _, _} -> reply_error(400, <<"Missing required field: account_id">>, Req);
            {_, undefined, _} -> reply_error(400, <<"Missing required field: session_id">>, Req);
            {_, _, undefined} -> reply_error(400, <<"Missing required field: estimated_amount">>, Req);
            _ when not is_binary(ServiceType) -> reply_error(400, <<"Invalid field: service_type">>, Req);
            _ ->
                case with_leg(SessionId, Body, fun(Key) -> charging_server:reserve(AccountId, Key, ServiceType, EstAmount) end) of
                    {ok, Res} ->
                        reply_json(200, Res, Req);
                    {error, insufficient_balance} ->
                        reply_error(402, <<"Insufficient balance for reservation">>, Req);
                    {error, account_not_found} ->
                        reply_error(404, <<"Account not found">>, Req);
                    {error, duplicate_session_id} ->
                        reply_error(409, <<"Duplicate session reservation">>, Req);
                    {error, Reason} ->
                        reply_error(error_status(Reason), iolist_to_binary(io_lib:format("Reservation failed: ~p", [Reason])), Req)
                end
        end
    end);

%%--------------------------------------------------------------------
%% POST /v1/charging/consume
%%--------------------------------------------------------------------
handle_request(<<"POST">>, <<"/v1/charging/consume">>, Req0) ->
    with_json_body(Req0, fun(Body, Req) ->
        AccountId   = field([<<"account_id">>], Body, undefined),
        SessionId   = field([<<"session_id">>], Body, undefined),
        ActualCharge = field([<<"actual_charge">>, <<"amount">>], Body, undefined),

        case {AccountId, SessionId, ActualCharge} of
            {undefined, _, _} -> reply_error(400, <<"Missing required field: account_id">>, Req);
            {_, undefined, _} -> reply_error(400, <<"Missing required field: session_id">>, Req);
            {_, _, undefined} -> reply_error(400, <<"Missing required field: actual_charge">>, Req);
            _ ->
                case with_leg(SessionId, Body, fun(Key) -> charging_server:consume(AccountId, Key, ActualCharge) end) of
                    {ok, Result} ->
                        reply_json(200, Result, Req);
                    {error, reservation_not_found} ->
                        reply_error(404, <<"Active reservation not found">>, Req);
                    {error, insufficient_balance} ->
                        reply_error(402, <<"Insufficient balance for over-consumption">>, Req);
                    {error, Reason} ->
                        reply_error(error_status(Reason), iolist_to_binary(io_lib:format("Consume failed: ~p", [Reason])), Req)
                end
        end
    end);

%%--------------------------------------------------------------------
%% POST /v1/charging/refund
%%--------------------------------------------------------------------
handle_request(<<"POST">>, <<"/v1/charging/refund">>, Req0) ->
    with_json_body(Req0, fun(Body, Req) ->
        AccountId = field([<<"account_id">>], Body, undefined),
        SessionId = field([<<"session_id">>], Body, undefined),

        case {AccountId, SessionId} of
            {undefined, _} -> reply_error(400, <<"Missing required field: account_id">>, Req);
            {_, undefined} -> reply_error(400, <<"Missing required field: session_id">>, Req);
            _ ->
                case with_leg(SessionId, Body, fun(Key) -> charging_server:refund(AccountId, Key) end) of
                    {ok, Result} ->
                        reply_json(200, Result, Req);
                    {error, reservation_not_found} ->
                        reply_error(404, <<"Active reservation not found">>, Req);
                    {error, Reason} ->
                        reply_error(error_status(Reason), iolist_to_binary(io_lib:format("Refund failed: ~p", [Reason])), Req)
                end
        end
    end);

%%--------------------------------------------------------------------
%% POST /v1/charging/events
%% POST /v1/charging/call
%%--------------------------------------------------------------------
handle_request(<<"POST">>, <<"/v1/charging/events">>, Req0) ->
    handle_charge_call_request(Req0);
handle_request(<<"POST">>, <<"/v1/charging/call">>, Req0) ->
    handle_charge_call_request(Req0);

%%--------------------------------------------------------------------
%% POST /v1/accounts/:account_id/topup
%% POST /v1/accounts/:account_id/recharge
%%--------------------------------------------------------------------
handle_request(<<"POST">>, <<"/v1/accounts/", Rest/binary>>, Req0) ->
    Parts = [P || P <- binary:split(Rest, <<"/">>, [global]), P =/= <<>>],
    case Parts of
        [AccountId, Action] when Action =:= <<"topup">> orelse Action =:= <<"recharge">> ->
            with_json_body(Req0, fun(Body, Req) ->
                Amount = field([<<"amount">>], Body, undefined),
                Description = maps:get(<<"description">>, Body, <<"Manual Account Topup">>),
                References = [maps:get(K, Body, undefined) || K <- [<<"reference_id">>, <<"idempotency_key">>, <<"ref_id">>]],
                ReferenceId = case [R || R <- References, R =/= undefined, R =/= null, R =/= <<>>] of
                    [First | _] -> First;
                    [] -> undefined
                end,
                case Amount of
                    undefined ->
                        reply_error(400, <<"Missing required field: amount">>, Req);
                    _ ->
                        case charging_server:topup(AccountId, Amount, Description, ReferenceId) of
                            {ok, Account} ->
                                reply_json(200, Account, Req);
                            {error, invalid_topup_amount} ->
                                reply_error(400, <<"Invalid topup amount: must be positive number">>, Req);
                            {error, account_not_found} ->
                                reply_error(404, <<"Account not found">>, Req);
                            {error, Reason} ->
                                reply_error(error_status(Reason), iolist_to_binary(io_lib:format("Topup failed: ~p", [Reason])), Req)
                        end
                end
            end);
        _ ->
            reply_error(404, <<"Endpoint not found">>, Req0)
    end;

%%--------------------------------------------------------------------
%% POST /v1/fault/simulate (Supervision Test)
%%--------------------------------------------------------------------
handle_request(<<"POST">>, <<"/v1/fault/simulate">>, Req) ->
    charging_server:crash_worker(),
    reply_json(200, #{<<"message">> => <<"Simulated worker fault injected. Supervisor will restart charging_server.">>}, Req);

%%--------------------------------------------------------------------
%% Fallthrough 404
%%--------------------------------------------------------------------
handle_request(_Method, _Path, Req) ->
    reply_error(404, <<"Endpoint not found">>, Req).

%%--------------------------------------------------------------------
%% Helper Functions
%%--------------------------------------------------------------------
handle_charge_call_request(Req0) ->
    with_json_body(Req0, fun(Body, Req) ->
        case charging_server:charge_call(Body) of
            {ok, Result} ->
                reply_json(200, Result, Req);
            {error, insufficient_balance} ->
                reply_error(402, <<"Insufficient balance for call charging">>, Req);
            {error, account_not_found} ->
                reply_error(404, <<"Account not found">>, Req);
            {error, missing_session_id} ->
                reply_error(400, <<"Missing required field: session_id or call_id">>, Req);
            {error, missing_duration} ->
                reply_error(400, <<"Missing required field: duration">>, Req);
            {error, Reason} ->
                reply_error(error_status(Reason), iolist_to_binary(io_lib:format("Call charging failed: ~p", [Reason])), Req)
        end
    end).

%% The first of these fields that is present and not null
field([], _Body, Default) -> Default;
field([Key | Rest], Body, Default) ->
    case maps:get(Key, Body, null) of
        null -> field(Rest, Body, Default);
        Value -> Value
    end.

%% Runs a reservation call on the key of the requested leg, and answers with the
%% session id and leg the client sent instead of that internal key.
with_leg(SessionId, Body, Fun) ->
    Leg = field([<<"leg">>], Body, <<"originating">>),
    case charging_server:leg_key(SessionId, Leg) of
        {error, Reason} -> {error, Reason};
        {ok, Key} ->
            case Fun(Key) of
                {ok, Result} -> {ok, Result#{<<"session_id">> => SessionId, <<"leg">> => Leg}};
                Error -> Error
            end
    end.

with_json_body(Req0, Fun) ->
    case cowboy_req:has_body(Req0) of
        false ->
            reply_error(400, <<"Missing request body">>, Req0);
        true ->
            {ok, RawBody, Req1} = cowboy_req:read_body(Req0),
            try jsx:decode(RawBody, [return_maps]) of
                Body when is_map(Body) ->
                    Fun(Body, Req1);
                _ ->
                    reply_error(400, <<"Invalid JSON body format">>, Req1)
            catch
                _:_ ->
                    reply_error(400, <<"Malformed JSON payload">>, Req1)
            end
    end.

%% internal_error means charging_server caught an unexpected exception for this
%% request (state was preserved); everything unlisted is a client-side input error.
error_status(internal_error) -> 500;
error_status(account_not_found) -> 404;
error_status(account_mismatch) -> 403;
error_status(account_not_active) -> 403;
error_status(already_charged) -> 409;
error_status(reservation_already_consumed) -> 409;
error_status(reservation_already_released) -> 409;
error_status(reservation_expired) -> 409;
error_status(_) -> 400.

reply_json(Status, MapData, Req) ->
    Headers = #{
        <<"content-type">> => <<"application/json">>,
        <<"server">> => <<"Erlang-OTP/25 cowboy/2.10.0">>
    },
    Body = jsx:encode(MapData),
    cowboy_req:reply(Status, Headers, Body, Req).

reply_error(Status, Message, Req) when is_binary(Message) ->
    Payload = #{
        <<"error">> => true,
        <<"status_code">> => Status,
        <<"message">> => Message,
        <<"timestamp">> => current_iso8601()
    },
    reply_json(Status, Payload, Req);
reply_error(Status, Message, Req) ->
    reply_error(Status, iolist_to_binary(io_lib:format("~p", [Message])), Req).

current_iso8601() ->
    {{Y, M, D}, {H, MM, S}} = calendar:universal_time(),
    iolist_to_binary(io_lib:format("~4..0B-~2..0B-~2..0BT~2..0B:~2..0B:~2..0BZ", [Y, M, D, H, MM, S])).
