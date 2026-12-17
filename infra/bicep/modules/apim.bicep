// Optional Azure API Management (Consumption tier) in front of the gateway Container App.
param name string
param location string
param backendUrl string
param publisherEmail string
param tags object = {}

resource apim 'Microsoft.ApiManagement/service@2023-05-01-preview' = {
  name: name
  location: location
  tags: tags
  sku: { name: 'Consumption', capacity: 0 }
  properties: { publisherEmail: publisherEmail, publisherName: 'CityCare Smart Hospital' }
}

resource api 'Microsoft.ApiManagement/service/apis@2023-05-01-preview' = {
  parent: apim
  name: 'citycare'
  properties: {
    displayName: 'CityCare Smart Hospital API'
    path: ''
    protocols: ['https']
    serviceUrl: backendUrl
    subscriptionRequired: false
  }
}

var methods = ['GET', 'POST', 'PUT']
resource ops 'Microsoft.ApiManagement/service/apis/operations@2023-05-01-preview' = [for m in methods: {
  parent: api
  name: 'all-${toLower(m)}'
  properties: { displayName: '${m} /*', method: m, urlTemplate: '/*' }
}]

resource policy 'Microsoft.ApiManagement/service/apis/policies@2023-05-01-preview' = {
  parent: api
  name: 'policy'
  properties: { format: 'rawxml', value: loadTextContent('../../apim/policy.xml') }
}

output gatewayUrl string = apim.properties.gatewayUrl
