from rest_framework import serializers


class TraceReceiptStepSerializer(serializers.Serializer):
    span_id = serializers.CharField()
    name = serializers.CharField()
    model = serializers.CharField(allow_null=True)
    total_tokens = serializers.IntegerField(allow_null=True)
    total_cost = serializers.FloatField(allow_null=True)
    input_tokens = serializers.IntegerField(allow_null=True)
    output_tokens = serializers.IntegerField(allow_null=True)
    cache_read_tokens = serializers.IntegerField(allow_null=True)
    cache_write_tokens = serializers.IntegerField(allow_null=True)
    reasoning_tokens = serializers.IntegerField(allow_null=True)
