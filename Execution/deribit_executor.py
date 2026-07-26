import requests
import logging
from typing import Dict, Any, Optional, List
from config_manager.config import ConfigManager
from Execution.order_validator import OrderValidator
from logger import setup_logging

class DeribitAPIException(Exception):
    """Exception raised for Deribit API errors"""
    pass

class AuthenticationService:
    """Handles authentication with Deribit API"""
    
    def __init__(self, api_key: str, api_secret: str, base_url: str):
        self.api_key = api_key
        self.api_secret = api_secret
        self.base_url = base_url
        self.logger = logging.getLogger("AuthenticationService")
    
    def authenticate(self, session: requests.Session) -> str:
        """Authenticate and return access token"""
        auth_url = self.base_url + 'public/auth'
        params = {
            'grant_type': 'client_credentials',
            'client_id': self.api_key,
            'client_secret': self.api_secret
        }
        
        response = session.get(auth_url, params=params)
        data = response.json()
        
        if 'result' not in data or 'access_token' not in data['result']:
            self.logger.error(f'Authentication failed: {data}')
            raise DeribitAPIException(f'Authentication failed: {data}')
        
        access_token = data["result"]["access_token"]
        session.headers.update({'Authorization': f'Bearer {access_token}'})
        return access_token

class APIClient:
    """Handles API communication with Deribit"""
    
    def __init__(self, base_url: str, session: requests.Session):
        self.base_url = base_url
        self.session = session
        self.logger = logging.getLogger("APIClient")
    
    def make_request(self, method: str, params: Dict[str, Any]) -> Any:
        """Make API request to Deribit"""
        payload = {
            'jsonrpc': '2.0',
            'id': 1,
            'method': method,
            'params': params
        }
        
        try:
            response = self.session.post(self.base_url, json=payload)
            data = response.json()
            
            if 'error' in data:
                error_msg = f"API error: {data['error']}"
                self.logger.error(error_msg)
                raise DeribitAPIException(error_msg)
                
            result = data.get('result')
            if result is None:
                self.logger.warning("API response has no result field")
            return result
            
        except requests.exceptions.RequestException as e:
            self.logger.error(f"Request failed: {str(e)}")
            raise DeribitAPIException(f"Request failed: {str(e)}")
        except ValueError as e:
            self.logger.error(f"Failed to parse API response: {str(e)}")
            raise DeribitAPIException(f"Failed to parse API response: {str(e)}")

class OrderExecutionService:
    """Handles order execution logic"""
    
    def __init__(self, api_client: APIClient, validator: OrderValidator):
        self.api_client = api_client
        self.validator = validator
        self.logger = logging.getLogger("OrderExecutionService")
    
    def buy_option(self, instrument_name: str, amount: float, order_type: str = "market", price: Optional[float] = None) -> Dict[str, Any]:
        """Place a buy order for an option"""
        try:
            validated_params = self.validator.validate_and_prepare_order_params(
                instrument_name=instrument_name,
                amount=amount
            )
            
            params = {
                'instrument_name': validated_params['instrument_name'],
                'amount': validated_params['amount'],
                'type': order_type
            }
            
            if order_type == "limit" and price is not None:
                params['price'] = price
            
            return self.api_client.make_request('private/buy', params)
            
        except Exception as e:
            self.logger.error(f"Error placing buy order: {str(e)}")
            raise DeribitAPIException(f"Buy order failed: {str(e)}")
    
    def sell_option(self, instrument_name: str, amount: float, order_type: str = "market") -> Dict[str, Any]:
        """Place a sell order for an option"""
        try:
            validated_params = self.validator.validate_and_prepare_order_params(
                instrument_name=instrument_name,
                amount=amount
            )
            
            params = {
                'instrument_name': validated_params['instrument_name'],
                'amount': validated_params['amount'],
                'type': order_type
            }
            
            return self.api_client.make_request('private/sell', params)
            
        except Exception as e:
            self.logger.error(f"Error placing sell order: {str(e)}")
            raise DeribitAPIException(f"Sell order failed: {str(e)}")
    
    def cancel_order(self, order_id: str) -> Dict[str, Any]:
        """Cancel a specific order"""
        params = {'order_id': order_id}
        return self.api_client.make_request('private/cancel', params)
    
    def cancel_all_orders(self) -> Dict[str, Any]:
        """Cancel all open orders"""
        return self.api_client.make_request('private/cancel_all_by_instrument', {})
    
    def get_open_orders(self, instrument_name: Optional[str] = None) -> List[Dict[str, Any]]:
        """Get open orders"""
        params = {}
        if instrument_name:
            params['instrument_name'] = instrument_name
        return self.api_client.make_request('private/get_open_orders_by_instrument', params)
    
    def get_order_status(self, order_id: str) -> Dict[str, Any]:
        """Get status of a specific order"""
        params = {'order_id': order_id}
        return self.api_client.make_request('private/get_order_state', params)

    def get_positions(self, currency: str = 'BTC') -> List[Dict[str, Any]]:
        """Open option positions as the *exchange* sees them.

        This is the authoritative answer that engine/reconciliation.py checks
        the local position store against - the only way to notice that the
        engine's book has drifted from reality."""
        params = {'currency': currency.upper(), 'kind': 'option'}
        return self.api_client.make_request('private/get_positions', params) or []

class OptionsExecutionModule:
    """Main execution module that orchestrates authentication and order execution"""
    
    def __init__(self, api_key: Optional[str] = None, api_secret: Optional[str] = None,
                 testnet: Optional[bool] = None):
        """Credentials come from config_manager/config.yaml by default. They can
        also be passed explicitly, which is how the web UI supplies keys held in
        its own credential store rather than requiring them to be written into
        the YAML file."""
        if api_key and api_secret:
            api_config = {'api_key': api_key, 'api_secret': api_secret,
                          'testnet': bool(testnet)}
        else:
            api_config = ConfigManager().get_api_credentials()
            if testnet is not None:
                api_config['testnet'] = testnet

        self.base_url = 'https://test.deribit.com/api/v2/' if api_config['testnet'] else 'https://www.deribit.com/api/v2/'
        self.session = requests.Session()
        self.session.headers.update({'Content-Type': 'application/json'})
        
        setup_logging()
        self.logger = logging.getLogger("deribit_executor")
        
        # Initialize services
        self.auth_service = AuthenticationService(api_config['api_key'], api_config['api_secret'], self.base_url)
        self.api_client = APIClient(self.base_url, self.session)
        self.validator = OrderValidator(testnet=bool(api_config['testnet']))
        self.execution_service = OrderExecutionService(self.api_client, self.validator)
        
        # Authenticate
        self.auth_service.authenticate(self.session)
    
    # Delegate all execution methods to the execution service
    def buy_option(self, instrument_name: str, amount: float, order_type: str = "market", price: Optional[float] = None) -> Dict[str, Any]:
        return self.execution_service.buy_option(instrument_name, amount, order_type, price)
    
    def sell_option(self, instrument_name: str, amount: float, order_type: str = "market") -> Dict[str, Any]:
        return self.execution_service.sell_option(instrument_name, amount, order_type)
    
    def cancel_order(self, order_id: str) -> Dict[str, Any]:
        return self.execution_service.cancel_order(order_id)
    
    def cancel_all_orders(self) -> Dict[str, Any]:
        return self.execution_service.cancel_all_orders()
    
    def get_open_orders(self, instrument_name: Optional[str] = None) -> List[Dict[str, Any]]:
        return self.execution_service.get_open_orders(instrument_name)
    
    def get_order_status(self, order_id: str) -> Dict[str, Any]:
        return self.execution_service.get_order_status(order_id)

    def get_positions(self, currency: str = 'BTC') -> List[Dict[str, Any]]:
        return self.execution_service.get_positions(currency)
