from rest_framework import serializers


class BillingUsageQuerySerializer(serializers.Serializer):
    days = serializers.ChoiceField(choices=[7, 30, 90], default=30)


class BillingUsageRecordSerializer(serializers.Serializer):
    day = serializers.DateField()
    service = serializers.CharField()
    label = serializers.CharField()
    spent_usd = serializers.DecimalField(max_digits=20, decimal_places=7)


class BillingUsageSerializer(serializers.Serializer):
    observed_at = serializers.DateTimeField()
    from_date = serializers.DateField()
    days = serializers.IntegerField()
    records = BillingUsageRecordSerializer(many=True)


class BillingBudgetRequestSerializer(serializers.Serializer):
    amount_usd = serializers.DecimalField(
        max_digits=12, decimal_places=2, min_value=1, allow_null=True
    )
    thresholds = serializers.ListField(
        child=serializers.IntegerField(min_value=1, max_value=99), min_length=1, max_length=3
    )

    def validate_thresholds(self, value):
        if value != sorted(set(value)):
            raise serializers.ValidationError("Alert thresholds must be distinct and increasing.")
        return value


class BillingBudgetSerializer(BillingBudgetRequestSerializer):
    spent_usd = serializers.DecimalField(max_digits=20, decimal_places=7, read_only=True)
    resets_at = serializers.DateTimeField(read_only=True)
