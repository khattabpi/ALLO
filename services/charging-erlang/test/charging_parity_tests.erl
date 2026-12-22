%% Runs tests/charging-cases.json against this engine over HTTP.
%% tests/test_charging_parity.py runs the same file against the Python engine.
-module(charging_parity_tests).
-include_lib("eunit/include/eunit.hrl").
-include("charging_types.hrl").

-define(BASE, "http://127.0.0.1:8085").

parity_test_() ->
    {setup,
     fun() ->
         {ok, _} = application:ensure_all_started(inets),
         {ok, _} = application:ensure_all_started(charging_service)
     end,
     fun(_) -> charging_server:reset_state() end,
     [{binary_to_list(Name), fun() -> run(Steps) end}
      || #{<<"name">> := Name, <<"steps">> := Steps} <- cases()]}.

%% EUnit runs in services/charging-erlang
cases() ->
    {ok, Json} = file:read_file("../../tests/charging-cases.json"),
    jsx:decode(Json, [return_maps]).

run(Steps) ->
    ok = charging_server:reset_state(),
    lists:foreach(fun step/1, Steps).

step(#{<<"set_status">> := Statuses}) ->
    maps:foreach(fun(Id, Status) ->
        update_state(2, fun(Accounts) ->
            maps:update_with(Id, fun(A) -> A#account{status = Status} end, Accounts)
        end)
    end, Statuses);
step(#{<<"expire_holds">> := true}) ->
    update_state(5, fun(Holds) -> maps:map(fun(_, H) -> H#reservation{expires_at = 1} end, Holds) end);
step(#{<<"status">> := Status} = Step) ->
    {Code, Body} = request(Step),
    ?assertEqual({Status, Step}, {Code, Step}),
    maps:foreach(fun(Key, Want) ->
        Got = maps:get(Key, Body, missing),
        case is_number(Want) andalso is_number(Got) of
            true -> ?assert(abs(Want - Got) < 0.000001, {Key, Got, Step});
            false -> ?assertEqual({Key, Want, Step}, {Key, Got, Step})
        end
    end, maps:get(<<"expect">>, Step, #{})).

request(#{<<"get">> := Path}) ->
    reply(httpc:request(get, {?BASE ++ binary_to_list(Path), []}, [], [{body_format, binary}]));
request(#{<<"post">> := Path, <<"body">> := Body}) ->
    reply(httpc:request(post, {?BASE ++ binary_to_list(Path), [], "application/json", jsx:encode(Body)},
                        [], [{body_format, binary}])).

reply({ok, {{_, Code, _}, _, Body}}) ->
    {Code, jsx:decode(Body, [return_maps])}.

%% There is no API to suspend an account or age a hold, so change the state record
%% directly: element 2 is the accounts map, element 5 the reservations map.
update_state(Element, Fun) ->
    sys:replace_state(charging_server, fun(S) -> setelement(Element, S, Fun(element(Element, S))) end),
    ok.
