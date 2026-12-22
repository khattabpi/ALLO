%%%-------------------------------------------------------------------
%%% @doc charging_rating
%%% Deterministic Telecom Rating Engine in Erlang.
%%% Implements exact 3GPP/BSS rating mathematics, destination classification,
%%% and tariff resolution with full parity to Phase 5.5 Golden Reference.
%%% @end
%%%-------------------------------------------------------------------
-module(charging_rating).

-include("charging_types.hrl").

-export([
    classify_destination/2,
    is_roaming/1,
    match_tariff/5,
    calculate_charge/2,
    rate_usage/6
]).

%%--------------------------------------------------------------------
%% @doc A subscriber roams when served by a network other than the home one.
%%--------------------------------------------------------------------
-spec is_roaming(#account{}) -> boolean().
is_roaming(#account{plmn = HPLMN, serving_plmn = VPLMN}) ->
    is_binary(VPLMN) andalso VPLMN =/= <<>> andalso VPLMN =/= HPLMN.

%%--------------------------------------------------------------------
%% @doc Price class of a charge: <<"domestic">> or <<"roaming_vplmn">>.
%% It depends on where the paying subscriber is, never on the other party. The
%% <<"roaming_vplmn">> hint lets a quote ask what a home subscriber would pay abroad.
%%--------------------------------------------------------------------
-spec classify_destination(#account{}, binary() | undefined) -> binary().
classify_destination(Account, DestHint) ->
    case is_roaming(Account) orelse DestHint =:= <<"roaming_vplmn">> of
        true -> <<"roaming_vplmn">>;
        false -> <<"domestic">>
    end.

%%--------------------------------------------------------------------
%% @doc Finds the best matching tariff rule from a list of #tariff{} records.
%% Evaluates rate_plan_id, service_type, destination_type, and dnn.
%%--------------------------------------------------------------------
-spec match_tariff(binary(), binary(), binary(), binary(), [#tariff{}]) -> 
    {ok, #tariff{}} | {error, tariff_not_found}.
match_tariff(RatePlanId, ServiceType, DestinationType, DNN, Tariffs) ->
    Candidates = lists:filter(fun(T) ->
        T#tariff.is_active =:= true andalso
        T#tariff.rate_plan_id =:= RatePlanId andalso
        T#tariff.service_type =:= ServiceType andalso
        (T#tariff.destination_type =:= DestinationType orelse T#tariff.destination_type =:= <<"any">>) andalso
        (T#tariff.dnn =:= DNN orelse T#tariff.dnn =:= <<"any">>)
    end, Tariffs),

    case Candidates of
        [] ->
            {error, tariff_not_found};
        [Single] ->
            {ok, Single};
        Multiple ->
            %% Sort by specificity: exact destination and exact dnn match preferred
            Sorted = lists:sort(fun(A, B) ->
                ScoreA = tariff_score(A, DestinationType, DNN),
                ScoreB = tariff_score(B, DestinationType, DNN),
                ScoreA > ScoreB
            end, Multiple),
            {ok, hd(Sorted)}
    end.

tariff_score(T, Dest, DNN) ->
    DestScore = case T#tariff.destination_type =:= Dest of true -> 2; false -> 0 end,
    DNNScore  = case T#tariff.dnn =:= DNN of true -> 1; false -> 0 end,
    DestScore + DNNScore.

%%--------------------------------------------------------------------
%% @doc Calculates billable charge according to 3GPP/BSS standard arithmetic:
%% BillableUnits = ceil(max(Units, MinUnits) / Granularity) * Granularity
%% UsageCharge = BillableUnits * (UnitRate / UnitSize)
%% TotalCharge = SetupCharge + UsageCharge
%% Unanswered or zero-length usage is free, setup charge included.
%%--------------------------------------------------------------------
-spec calculate_charge(number(), #tariff{}) -> 
    {ok, BillableUnits :: integer(), SetupCharge :: float(), UsageCharge :: float(), TotalCharge :: float()}.
calculate_charge(Units, #tariff{}) when Units == 0 ->
    {ok, 0, 0.0, 0.0, 0.0};
calculate_charge(Units, #tariff{} = T) ->
    MinUnits = max(to_float(Units), to_float(T#tariff.min_units)),
    Granularity = to_float(T#tariff.granularity_units),
    UnitSize = to_float(T#tariff.unit_size),
    UnitRate = to_float(T#tariff.unit_rate),
    SetupCharge = to_float(T#tariff.setup_charge),

    BillableUnits = case T#tariff.rounding_policy of
        <<"CEIL">> ->
            ceil_div(MinUnits, Granularity) * T#tariff.granularity_units;
        _ ->
            round(MinUnits)
    end,

    UsageCharge = round4(to_float(BillableUnits) * (UnitRate / UnitSize)),
    TotalCharge = round4(SetupCharge + UsageCharge),
    {ok, BillableUnits, SetupCharge, UsageCharge, TotalCharge}.

%%--------------------------------------------------------------------
%% @doc End-to-end rating execution for an account and usage parameters.
%%--------------------------------------------------------------------
-spec rate_usage(#account{}, binary(), binary(), binary(), number(), [#tariff{}]) ->
    {ok, #rated_event{}} | {error, term()}.
rate_usage(#account{} = Account, CalleeOrDest, ServiceType, DNN, Units, Tariffs) ->
    Destination = classify_destination(Account, CalleeOrDest),
    case match_tariff(Account#account.rate_plan, ServiceType, Destination, DNN, Tariffs) of
        {error, Reason} ->
            {error, Reason};
        {ok, Tariff} ->
            {ok, BillableUnits, Setup, Usage, Total} = calculate_charge(Units, Tariff),
            Explanation = iolist_to_binary(io_lib:format(
                "Rated under ~s (~s/~s): setup ~4.4f LAB + ~p units @ ~4.4f LAB/~p units = ~4.4f LAB",
                [Tariff#tariff.id, ServiceType, Destination, Setup, BillableUnits, 
                 Tariff#tariff.unit_rate, Tariff#tariff.unit_size, Total])),
            
            RatedEvent = #rated_event{
                id = generate_id(<<"re-">>),
                account_id = Account#account.id,
                tariff_id = Tariff#tariff.id,
                service_type = ServiceType,
                destination_type = Destination,
                source_units = to_float(Units),
                billable_units = BillableUnits,
                setup_charge = Setup,
                usage_charge = Usage,
                total_charge = Total,
                currency = Account#account.currency,
                rating_status = <<"SUCCESS">>,
                explanation = Explanation,
                created_at = current_iso8601()
            },
            {ok, RatedEvent}
    end.

%%--------------------------------------------------------------------
%% Internal helpers
%%--------------------------------------------------------------------
to_float(N) when is_integer(N) -> float(N);
to_float(N) when is_float(N) -> N.

ceil_div(A, B) ->
    Val = A / B,
    case Val > float(trunc(Val)) of
        true -> trunc(Val) + 1;
        false -> trunc(Val)
    end.

round4(Float) ->
    round(Float * 10000.0) / 10000.0.

generate_id(Prefix) ->
    Unique = integer_to_binary(erlang:unique_integer([positive, monotonic])),
    <<Prefix/binary, Unique/binary>>.

current_iso8601() ->
    {{Y, M, D}, {H, MM, S}} = calendar:universal_time(),
    iolist_to_binary(io_lib:format("~4..0B-~2..0B-~2..0BT~2..0B:~2..0B:~2..0BZ", [Y, M, D, H, MM, S])).
