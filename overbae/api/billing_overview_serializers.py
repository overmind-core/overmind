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
